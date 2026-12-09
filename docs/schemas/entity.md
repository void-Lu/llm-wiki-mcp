# `entity` Schema

| 项 | 值 |
| --- | --- |
| frontmatter `type` | `entity` |
| 位置 | `wiki/entities/<entity>/` |
| 说明 | 可复用的命名对象（含 shared-specs 等） |

共有字段见 [common.md](common.md)。

- 可使用 `related_pages` 关联已有 Wiki 路径。
- 实体通过 `wiki_write_note` 创建时省略 `project`。公共规范由 `wiki_manage_shared_spec` 单独维护。项目需要采用时，按项目事实导入或适配相应规则。

## 公共规范与校验脚本

| 资产 | Vault 相对路径 | 写入方式 |
| --- | --- | --- |
| 公共正文 | `wiki/entities/shared-specs/<scope>/specs/<tier>/<file>.md` | `wiki_manage_shared_spec(asset_kind="spec", ...)` |
| 校验脚本 | `wiki/entities/shared-specs/<scope>/scripts/<file>` | `wiki_manage_shared_spec(asset_kind="script", ...)` |

`scope` 为 `general` 或 `netsuite`，`tier` 为 `common` 或 `scenarios`。公共正文以 `applies_to` 和 `conditions` 标明适用范围，`derived_from` 关联已有项目镜像页。显式提交 `sources` 时，服务校验实际的 `raw/sources/**` 文件并计算 `source_hashes`。更新时省略 `sources` 保留现有溯源。旧扁平页可读，并可用 `operation="delete"` 清理。

脚本是 UTF-8 文本资产，后缀限 `.py`、`.js`、`.mjs`、`.sh`、`.ps1`、`.json`。服务统一为 LF 行尾，文件不含服务注入的 frontmatter 或 H1。通过 `wiki_list` 和 `wiki_get` 枚举及读取，`wiki_query` 排除脚本正文。分发与项目配置见 [llm-wiki shared-spec reference](../../skills/llm-wiki/references/shared-spec-vault.md)。
