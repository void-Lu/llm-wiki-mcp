# 导航与索引 Schema

| frontmatter `type` | 位置 | 说明 |
| --- | --- | --- |
| `index` | `wiki/index.md`、`wiki/concepts/index.md`、`wiki/entities/index.md`、`wiki/memories/index.md` | 内容目录 |
| `project_index` | `wiki/projects/<project>/index.md` | 项目内目录，按 specs / plans / troubleshooting / researches 分组 |
| `overview` | `wiki/overview.md` | 自动统计和最近日志摘要 |
| `archive` | `archives/bundles/<yyyy>/<mm>/<archive-id>/` | 过时、废弃或超限归档的 wiki 文档；不参与活动索引 |

共有字段见 [common.md](common.md)。结构页可不包含 `sources`。生成的导航索引只能由导航或 admin 边界写入，普通 `wiki_update` / `wiki_write_note` 不能覆盖。
