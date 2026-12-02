# Logging Guidelines

> How logging is done in this project.

---

## Overview

 
Document your project's logging conventions here.

Questions to answer:
- What logging library do you use?
- What are the log levels and when to use each?
- What should be logged?
- What should NOT be logged (PII, secrets)?
 

Wiki 当前以 `wiki/log.md` 与 `archives/log/**` 作为可审计 Markdown 日志；`src/wiki/wiki_log.py:append_log_entry` 负责条目渲染、脱敏、journal 去重和 operation index，`src/wiki/log_volume.py:publish` 负责字节物理布局、轮转和归档写入。归档 event 的结构由 archive service 自己维护；不要把 Wiki log 当作 SQLite 事务日志。

---

## Log Levels

 

普通记录先对 operation/title/project/status 等 display 字段执行 `PrivacyPolicy` 所属的显示脱敏；路径和 source 通过 `normalize_vault_relative` 校验。不可安全表示的 locator 写成 `[UNSAFE_LOCATOR]`，不得写入脱敏占位符伪造路径。

---

## Structured Logging

 

日志 block 保持固定 heading、字段顺序和 vault-relative POSIX wikilink。轮转以完整 block 和 UTF-8 字节预算为单位；归档详情、分卷和导航必须可互相解析。业务 operation 应使用稳定 operation/archive ID，不能写进用户正文。

---

## What to Log

 

记录用户可复核的 operation、状态、相对路径、来源相对路径和稳定 ID；轮转/归档结果应可通过既有索引重新发现。写入失败应保留原记录集合，不借助 raw 文件删改来“修复”容量。

---

## What NOT to Log

 

不得记录凭据、PII 原文、查询正文、绝对路径、config/model/executable path、异常 traceback 或原始异常文本。warning 中的输入 locator 也必须先经过安全规范化；不安全值只能使用稳定占位符或稳定 code。

## Implementation / Test Anchors

- `src/wiki/wiki_log.py:_render_log_entry`、`_safe_log_locator`、`append_log_entry`
- `src/wiki/log_volume.py:publish`、`split_blocks`、`join_blocks`、`read_blocks`
- `src/common/privacy_policy.py:normalize_vault_relative`
- `tests/wiki/test_wiki_log.py`、`tests/common/test_privacy_policy.py`

页面审计必须携带内部 `operation_id`。有 `PageOperationStore` 的写入路径在
`append_log_entry` 写入前先按 operation ID 查询 `audit_log` 阶段；阶段未成功或没有 operation
journal 时，才使用 vault-local `.llm-wiki/log-operation-index.json` 做跨进程/历史兜底。manifest
首次使用、缺失或损坏时扫描 active log 与 archived log 一次并返回可观测 rebuild 标记，正常
append 不遍历 archive。同一 operation 的重放或 repair 只能返回 `deduplicated: true`，不能
产生第二个 audit block。
日志/轮转写入成功后才原子更新 manifest；manifest 更新失败时下一次加载必须从日志 rebuild，
不把多个 Markdown 文件与 manifest 伪装成跨文件事务。operation ID 不替代路径/来源的安全
规范化，也不得作为正文或展示元数据写入 page-state journal。

### Implementation / Test Anchors

- `src/wiki/wiki_models.py:WikiLogEntry.operation_id`
- `src/wiki/wiki_log.py:append_log_entry`
- `tests/wiki/test_page_repair.py`

查询 telemetry 使用 `QueryTelemetry.finish_once` 作为终态 owner，区分
`completed`、`failed`、`timeout`、`cancelled`。timeout/cancelled 只能保留
稳定 hash、scope、stage/state 和计时信息；`normalized_query_redacted` 与
`passage_ids` 必须为空，不能把取消前的成功候选当作已完成答案。完成/超时
竞态只能写一条终态记录。

### Implementation / Test Anchors

- `src/retrieval/query_telemetry.py:QueryTelemetry.finish_once`
- `src/retrieval/query_cancellation.py:QueryCancellationContext`
- `tests/retrieval/test_query_telemetry.py`
