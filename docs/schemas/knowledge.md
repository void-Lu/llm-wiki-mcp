# `concept` / `knowledge` Schema

| 项 | 值 |
| --- | --- |
| frontmatter `type` | `concept` 或 `knowledge` |
| 位置 | `wiki/concepts/<domain>/` |
| 说明 | 跨项目领域知识、API 参考、场景实践 |

共有字段见 [common.md](common.md)。

- `domain` 对应该目录名。
- 不要写空的 `project:`；这类页面是跨项目知识，不绑定单个项目。
- `wiki_upsert` 在省略 `project` 时默认写入概念页目录，可传 `concept_domain` 或显式 `path` 指定领域。
