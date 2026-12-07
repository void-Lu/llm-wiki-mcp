# Database Guidelines

> Database patterns and conventions for this project.

---

## Overview

 
Document your project's database conventions here.

Questions to answer:
- What ORM/query library do you use?
- How are migrations managed?
- What are the naming conventions for tables/columns?
- How do you handle transactions?
 

项目使用 Python `sqlite3` 管理 archive journal、retrieval projection 和 queue state。每个 store 有明确文件所有者和 scope；普通 status/query 只能读取，不得因为缺失文件而初始化目录、建表、迁移或 checkpoint。`SupersedeRegistry` 是遗留 generation rows 的写入/迁移 owner，独占 `.llm-wiki/supersede-state.sqlite3`；状态边界使用 `SupersedeRegistry.read_status()`，只读观察新库或可迁移的旧表，不在 `wiki_status` 中触发迁移。

`KnowledgeDependencies` 是 Wiki provenance 的可重建 projection owner：页面先完成来源
预检和事实写入，再登记 `knowledge_pages`/`source_edges`。edge 的 `source_path` 使用
与 `SourceProvenanceResolver` 相同的 platform `path_key`，`source_hash` 是实际 raw
字节 hash；`source_changed(path_key, new_hash)` 只失效 hash 不同的 edge。页面文件与
SQLite 不伪装成跨介质 ACID，projection 失败必须可报告并可 rebuild。

页面操作使用独立的 `PageOperationStore`，文件固定为
`.llm-wiki/page-state.sqlite3`，不允许复用 archive 的 `state.sqlite3`。其 schema 只保存
`page_operations`、`page_operation_stages`、opaque `update_plans` 和 schema version；正文、
标题展示 metadata、原始异常文本不得入库。SQLite 写操作使用参数化 SQL、`BEGIN IMMEDIATE`、
busy timeout、commit/rollback 和明确的 schema version 检查；未知版本返回
`page_state_incompatible`，锁竞争返回 `page_state_busy`。

跨模块访问必须通过 `PageOperationStore.database_path`、`connection()`、
`plan_connection()` 与 `normalize_page_path()` 等公开 helper；消费者不得调用
`_connection` 或 `_normalize_page_path`。repair/read projection 可使用
`PageOperation.to_dict()`，但 stage result 必须再经过 store 的 safe-stage whitelist，
不得把正文、绝对路径、异常全文或任意 metadata 带出。

---

## Query Patterns

 

SQL 必须参数化；读路径通过固定 SELECT 和只读连接完成。写服务拥有建表、commit、rollback 和 schema 初始化；读服务不能 fallback 到写服务。连接必须在 `finally` 中关闭。

---

## Migrations

 

schema 变更必须另有迁移/回滚设计，不能藏在 status 或普通 query 中。未知/缺失/未来 schema 返回稳定的 `*_incompatible`，ACL/打开失败返回稳定的 `*_unavailable`，均不得修复文件。

---

## Naming Conventions

 

表名和列名使用现有 snake_case；archive 状态固定读取 `archive_operations`、`tombstones` 及其必需 schema。检索 store 的 active/raw/archive 文件分离，路径必须 containment 在 vault 内。

内容目录读路径使用现有 retrieval store 的 `pages` 表 metadata-only 查询。`wiki_list`
和 `wiki_get` 每个请求只选择一个 `active`、`raw` 或 `archive` store，以 SQLite
`mode=ro` 打开；keyset 查询必须参数化并绑定 schema/scope/filter/fingerprint/cursor。
目录读取不得 join `passages`、调用 `page_candidates()`、创建缺失数据库或写入
cursor/state。

---

## Common Mistakes

 

禁止在 read-only status 中调用会 `mkdir`、`CREATE TABLE`、`commit`、`checkpoint`、`attach` 或 migration 的 service。禁止用字符串拼接用户输入形成 SQL；禁止将 SQLite 与 Markdown 文件操作假装为跨介质 ACID。

## Implementation / Test Anchors

- `src/archive/archive_status_reader.py:ArchiveStatusReader.status`
- `src/archive/archive_service.py:ArchiveService`（唯一 archive 写 owner）
- `src/retrieval/retrieval_index.py:RetrievalIndexStore.status`
- `tests/archive/test_archive_status_reader.py`
- `src/wiki/knowledge_dependencies.py:KnowledgeDependencies`
- `src/wiki/source_provenance.py:source_path_key`
- `tests/wiki/test_knowledge_dependencies.py`
- `src/wiki/page_operation_store.py:PageOperationStore`
- `src/wiki/page_operation_store.py:UpdatePlan`
- `tests/wiki/test_page_operation_store.py`
- `src/wiki/content_reference.py:ContentRefV1`
- `src/wiki/catalog_cursor.py:CatalogCursor`
- `src/wiki/content_catalog.py:ContentCatalogService`
- `tests/wiki/test_content_catalog.py`
