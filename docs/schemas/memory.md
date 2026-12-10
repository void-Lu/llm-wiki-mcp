# `memory` Schema

| 项 | 值 |
| --- | --- |
| frontmatter `type` | `memory` |
| 位置 | `wiki/memories/`，例如 `wiki/memories/brief.md` |
| 说明 | 跨任务常驻短记忆（Core / 简报，以及后续耐久的站立记忆） |

共有字段见 [common.md](common.md)。

## 用途

Core / 简报存放跨任务都成立、但和当前问题往往对不上关键词的短记忆：偏好、硬性约束、当前在用的项目、常踩的坑。新会话开场先读 `wiki/memories/brief.md`，避免只靠检索时这些站立信息被任务词挤掉。

## 边界

- 保持精简；各宿主通过 MCP 指令定位 `llm-wiki` Skill，按需读取完整规则。
- 不是项目规格，不是会话原文，也不是整库目录。
- 由 AI 按已证实的稳定事实自主维护；用户显式指令优先。不要把未确认的偏好或项目列表写成既成事实；新旧偏好或约束冲突时先分析并交由人裁定。不期望使用者手改本页或其他 Wiki 页面。
- 不接受 `project` 或 `domain`。导航索引为 `wiki/memories/index.md`。
