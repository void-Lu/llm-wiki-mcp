# `entity` Schema

| 项 | 值 |
| --- | --- |
| frontmatter `type` | `entity` |
| 位置 | `wiki/entities/<entity>/` |
| 说明 | 可复用的命名对象（含 shared-specs 等） |

共有字段见 [common.md](common.md)。

- 可使用 `related_pages` 关联已有 Wiki 路径。
- 不接受 `project` 参数；通用规范应落在 `wiki/entities/shared-specs/`，不要镜像进每个项目的 `specs/`。
