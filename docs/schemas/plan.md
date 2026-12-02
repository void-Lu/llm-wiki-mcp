# `plan` Schema

| 项 | 值 |
| --- | --- |
| frontmatter `type` | `plan` |
| 位置 | `wiki/projects/<project>/plans/` |
| 说明 | 实施计划 |

共有字段见 [common.md](common.md)。

project 必填。可选 status。空目录可等有第一篇再创建，但是默认项目结构的一部分。

项目默认子目录只保留 `specs/`、`plans/`、`troubleshooting/`、`researches/`，外加项目 `index.md`。不要再把 `architecture/`、`pipelines/` 或项目级 `scripts/` 当作标准 Wiki 目录。
