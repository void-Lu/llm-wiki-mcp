# `spec` Schema

| 项 | 值 |
| --- | --- |
| frontmatter `type` | `spec` |
| 位置 | `wiki/projects/<project>/specs/` |
| 说明 | 规格文档 |

共有字段见 [common.md](common.md)。

project 必填，应与目录名一致。可选 status、related_objects、related_scripts。

项目默认子目录只保留 `specs/`、`plans/`、`troubleshooting/`、`researches/`，外加项目 `index.md`。不要再把 `architecture/`、`pipelines/` 或项目级 `scripts/` 当作标准 Wiki 目录。
