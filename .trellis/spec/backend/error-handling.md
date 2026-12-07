# Error Handling

> How errors are handled in this project.

---

## Overview

 
Document your project's error handling conventions here.

Questions to answer:
- What error types do you define?
- How are errors propagated?
- How are errors logged?
- How are errors returned to clients?
 

公共边界以 `src/app/public_contracts.py` 的 `PublicError`/`PublicResult` 为唯一错误合同，领域层仍可使用带稳定 `code` 的专用异常或结果字典。MCP tool 通过 `src/app/server.py:_register` 统一执行异常映射和结果投影。

---

## Error Types

 

常见领域错误包括 `RuntimeConfigError`、`WikiWriteError`、`ChatMemoryError`、`ArchiveError` 和检索层的专用错误。异常必须携带稳定 code；未知异常只能映射到 `internal_error`，不得把异常文本当作公共消息。

摄入与 provenance 错误由 `IngestSnapshotError`/`SourceProvenanceError` 提供稳定 code，
至少覆盖 `source_not_file`、`source_not_found`、`source_path_not_allowed`、
`path_escape`、`source_changed_during_read`、`source_changed`、`source_read_failed`、
`source_hashes_server_owned` 和 `dependency_update_failed`。底层绝不把绝对来源路径或
原始 `OSError` 文本拼入公共结果。

---

## Error Handling Patterns

 

领域层在能够恢复或给出业务分支时返回 `{ok, code, error}`；边界层随后规范化为公共 envelope。`_register` 捕获未处理异常，调用 `public_error_from_exception`，再调用 `project_public_result`。不要在低层捕获后拼接绝对路径、秘密、正文或 traceback。

---

## API Error Responses

- wiki_get 的 total_body_budget_clamped 是成功响应 warning，不是领域错误
  code。自动分页必须复用 body cursor 的 content hash、scope 和 vault 校验；
  任一页发生 cursor stale、hash mismatch、scope mismatch 或内容变更时，
  丢弃本次累积正文并返回稳定错误，不返回混合版本的部分成功。
 

失败结果至少包含 `ok=false`、稳定 `code`、稳定短 `message`、兼容字段 `error`、`retryable` 和随机 `correlation_id`。成功/失败均使用结构化 MCP output；错误消息由 code 映射，未知 code 使用固定内部错误消息。

---

## Common Mistakes

 

禁止把 `str(exc)`、配置/模型/可执行文件路径、用户输入 locator 或 traceback 直接返回。禁止为兼容旧客户端恢复已删除的 `metadata`/`absolute_path` 字段。新增 code 时必须同时补公共消息映射、测试和实现 anchor。

## Implementation / Test Anchors

- `src/app/public_contracts.py:PublicError`、`public_error_from_exception`、`project_public_result`
- `src/app/server.py:StrictMCPServer`、`_register`
- `tests/app/test_public_contracts.py`、`tests/app/test_server_tools.py`
- `src/wiki/ingest_snapshot.py:IngestSnapshotter`
- `src/wiki/source_provenance.py:SourceProvenanceResolver`
- `tests/wiki/test_ingest_snapshot.py`、`tests/wiki/test_source_provenance.py`

页面 commit/repair 的稳定 code 包括：`expected_hash_required`、
`expected_hash_mismatch`、`update_plan_required`、`plan_unknown`、`plan_expired`、
`plan_claimed`、`plan_used`、`plan_base_mismatch`、`plan_intent_drift`、
`write_failed_precommit`、`operation_conflict`、`projection_repair_required`、
`plan_consume_pending`、`page_state_busy` 和 `page_state_incompatible`。页面事实已提交
而投影失败时，领域结果保持 `ok=true/state=repair_pending`，公共 projector 只保留稳定
code、operation ID（如适用）和 `repair_action`，不得泄露正文、绝对路径或异常文本。

### Implementation / Test Anchors

- `src/app/public_contracts.py:_ERROR_MESSAGES`
- `src/wiki/page_mutation.py:PageMutationCoordinator`
- `src/wiki/page_operation_store.py:UpdatePlanError`
- `tests/wiki/test_page_mutation.py`、`tests/wiki/test_page_operation_store.py`

内容目录/只读读取的稳定 code 包括：`invalid_content_ref`、
`content_ref_scope_mismatch`、`index_missing`、`index_incompatible`、
`catalog_page_size_invalid`、`catalog_cursor_invalid`、`catalog_cursor_stale`、
`content_not_found`、`content_hash_mismatch`、`content_budget_exceeded`、
`content_binary_body_unsupported`、`archive_manifest_invalid`、
`archive_payload_missing` 和 `archive_hash_mismatch`。这些 code 不能回显绝对
路径、bundle 物理位置、正文或异常文本。

### Implementation / Test Anchors

- `src/wiki/content_reference.py:ContentReferenceError`
- `src/wiki/catalog_cursor.py:CatalogCursorError`
- `src/wiki/content_catalog.py:ContentCatalogError`
- `src/app/public_contracts.py:_ERROR_MESSAGES`
- `tests/wiki/test_content_reference.py`、`tests/wiki/test_catalog_cursor.py`、
  `tests/wiki/test_content_catalog.py`

查询取消/容量的稳定 code 包括 `query_timeout`、`query_cancelled` 和
`query_capacity_exhausted`。公共响应只允许带 `cancelled_stage` 与
`worker_state` 等安全状态；`cancellation_pending` 表示真实 worker 尚未
退出，不能被改写成已强杀或已释放。取消/超时为可重试结果，但不得将
底层异常、线程对象、绝对路径或 query 正文放入 message。

### Implementation / Test Anchors

- `src/retrieval/query_cancellation.py:QueryCancelled`、`QueryExecutionRegistry`
- `src/app/public_contracts.py:_ERROR_MESSAGES`、`_RETRYABLE_CODES`
- `tests/retrieval/test_query_execution_registry.py`、`tests/app/test_server_tools.py`
