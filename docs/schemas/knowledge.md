# `concept` / `knowledge` Schema

| 项 | 值 |
| --- | --- |
| frontmatter `type` | `concept` 或 `knowledge` |
| 位置 | `wiki/concepts/<domain>/` |
| 说明 | 跨项目领域知识、API 参考、场景实践 |

共有字段见 [common.md](common.md)。

- `domain` 对应该目录名。
- 不要写空的 `project:`；这类页面是跨项目知识，不绑定单个项目。
- `wiki_write_note(note_type="knowledge")` 写入此树，不接受 `project`。
