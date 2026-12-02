# `researches` Schema

| 项 | 值 |
| --- | --- |
| frontmatter `type` | `researches` |
| 位置 | `wiki/projects/<project>/researches/` |
| 说明 | 项目调查结果、代码阅读结论、专题研究沉淀 |

共有字段见 [common.md](common.md)。

project 必填。可选 zentao_urls。空目录可等有第一篇再创建。

项目默认子目录只保留 `specs/`、`plans/`、`troubleshooting/`、`researches/`，外加项目 `index.md`。不要再把 `architecture/`、`pipelines/` 或项目级 `scripts/` 当作标准 Wiki 目录。
