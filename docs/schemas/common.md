# 通用 Frontmatter Schema

适用于所有 `wiki/**/*.md` 页面（`wiki/log.md` 除外）。项目目录类型、记忆页和导航页的差异字段见各分册。

`wiki/` 内的知识完全由 AI 维护。人工只把新的 raw 文档引入库，不手改 wiki 页面。Agent 按任务价值自主读取和维护；用户显式指令优先，遇到实质冲突先分析证据再请用户裁定。

## 核心字段

```yaml
---
type: concept          # 见各类型分册
title: 页面标题
summary: 一句话摘要
tags:
  - example-tag
sources:
  - raw/sources/projects/project-a/docs/source.md
source_hashes: {}      # 由服务端根据已校验 sources 重算，不要手改
freshness: fresh       # fresh | stale | review_required
lifecycle: active      # active | stale | review_required | superseded | deprecated | archived
---
```

要求：

- `type`、`title` 是核心字段。
- 知识页应尽量包含 `sources`；`index` / `overview` / `project_index` 这类结构页可不包含来源。
- 已退役字段：`generated`（不再区分人工页与生成页）、以及作为其伴随标记的 `maintenance: auto|manual`。读写工具会剥离这些字段，不要再写入。内部依赖投影仍可在数据库中保留兼容列，但不出现在页面 frontmatter。
- `sources` 中引用 `raw/...` 时，路径必须真实存在；删除或归档 source 时应通过 `wiki_upsert` 的 `archive`/CLI admin 生命周期处理。
- 通用概念页不要写空的 `project:`；项目页的 `project` 必填，且应与目录名一致（小写 kebab）。
- 可选：`aliases`、`questions`、`replaced_by`、`review_after`（到期再审日期，ISO 日期即可）。
- 新页面标题和摘要应能让 `wiki/index.md` 成为有效导航入口。

## 参考来源

Wiki 页面正文可以在末尾追加固定的 `## 参考来源` 段落，用 `related_pages=[{"path": "wiki/...md", "title": "..."}]` 记录本次采纳的其他 Wiki 页面；工具会校验目标存在于 `wiki/` 下并写成去掉 `.md` 扩展名的 `[[wikilink|标题]]`。raw 文档不写入该段落，而应通过 frontmatter 的 `sources`（仅允许存在的 `raw/sources/**` 文件）追踪；chat 历史继续使用 `chat_derived` + `chat_sources`，不混入 Wiki 链接或 raw `sources`。

## 写入与覆盖规则

1. Wiki 页面只能写入固定结构：`wiki/projects/<project>/{specs,plans,troubleshooting,researches}/`、`wiki/concepts/<domain>/`、`wiki/entities/<entity>/`、`wiki/memories/`。不可变归档内容只能由归档生命周期写入 `archives/bundles/<yyyy>/<mm>/<archive-id>/`。
2. `wiki/` 全部由 AI 维护，写入工具可更新已有 wiki 页面。不再用 `generated` 区分或保护所谓人工页；实质冲突须先分析并由用户裁定。
3. 受控更新（`wiki_upsert` 的 `upsert_page`）时锁定字段不可改值：`type`、`created`、`concept_id`、`entity_id`、`entity_type`、`source_path`、`source_hash`（改值返回 `locked_field`）。`title`、`aliases` 等其他字段可以通过 `frontmatter_patch` 修改；改标题只能用 frontmatter `title`，正文开头与标题不同的 `# H1` 会被丢弃并返回 `title_heading_ignored` 警告。`frontmatter_patch` 中给出的字段整体替换原值（数组不合并，因此可以删除别名），未给出的字段保持不变；`sources` 由服务端校验并重算 `source_hashes`。更新后不会再写 `generated` 或 `maintenance: auto|manual`。
4. 文件名和路径段必须是 Windows 安全的单段名称：不得包含 `<>:"|?*`、控制字符、ADS 冒号、保留设备名、尾随点或空格。
5. 写入前必须脱敏手机号、邮箱、API key、token 等敏感信息。

## 维护原则

1. `raw/` 是来源事实层：保存 source snapshot、manifest 和项目原始资料；除 ingest/update 生命周期外，不把它当成普通可编辑笔记。会话结束不得自动写入 `raw/`；模型按需摄入单个已存在的相关文件，人工也可引入新的 raw 文档。
2. `wiki/` 是知识编译层，完全由 AI 维护：页面可以总结、关联、比较、综合；声明来源时必须通过 `sources` / `source_hashes` 追溯到具体 raw snapshot。不要求、也不期望使用者手改 wiki 页面。
3. `purpose.md` 描述当前 vault 的研究范围；本目录描述维护规则；`wiki/index.md` 是内容目录；`wiki/log.md` 是时间线；`wiki/memories/brief.md` 是跨任务短简报。
4. 优先维护可读 Markdown、YAML frontmatter 和 `[[wikilink]]` 图谱；不要把 embedding/vector DB 作为主路径。
5. 生成内容要小步、可审计：raw snapshot 先落盘并建立 raw 索引；正式 Wiki 页面通过既有 note/update 工具维护，常规无冲突时可自主执行，写入前检查预览和来源变化。
