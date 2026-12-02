# Wiki Frontmatter Schema

本目录是 LLM Wiki 插件的 schema 规范，由插件项目维护。Vault 知识库只维护内容，不要在 vault 里再放一份 schema 说明（包括不要再初始化 `schema.md`）。

检索默认仍是词法 FTS，不要把 embedding / 向量库当作主路径。

## 文档组织

- [common.md](common.md)：所有正式 Wiki 页共有的 frontmatter、来源追踪、写入与覆盖规则。
- 按目录类型补充字段与落点：
  - [spec.md](spec.md)、[plan.md](plan.md)、[troubleshooting.md](troubleshooting.md)、[researches.md](researches.md)
  - [knowledge.md](knowledge.md)（`concept` / `knowledge`，落在 `wiki/concepts/`）
  - [entity.md](entity.md)
  - [memory.md](memory.md)（`wiki/memories/`，含 Core / 简报）
  - [project_index.md](project_index.md)（含根目录 `index` 与 `overview`）

已退役、不再作为默认项目目录或标准写入类型：`architecture`、`pipelines`。存量页面仍可读、可检索，但新写入应改用 `specs/`、`plans/`、`troubleshooting/` 或 `researches/`。
