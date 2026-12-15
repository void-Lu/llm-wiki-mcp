# LLM Wiki 2.2 领域词汇

本表描述 v2 的公开 MCP、知识事实、派生索引与生命周期边界。v1 工具名只用于迁移说明；当前接口以五工具 schema 为准。

## 知识与来源

**Vault**：由 Markdown、Raw 来源、归档包与三份派生索引组成的逻辑知识库根目录。Vault 是数据边界；操作不得把绝对主机路径作为公开定位符。

**Raw snapshot**：一次摄入保存的来源字节及其 hash。默认 Raw 来源按版本追加，更新不会覆盖旧字节或静默改变已有页面的来源身份。经确认登记的目录镜像仅在其独立 `raw/sources/file/<目录名>` 子树内原地同步，并以私有基线、引用检查、预览确认和一代哈希校验备份保护。

**Registered Raw mirror**：由本地 `raw sync` 绑定外部完整 Markdown 或已验证 NetSuite 清单快照的独立 Raw 子目录。只有镜像入口可更新其托管文件；Store 拦截其他写入、归档和恢复。镜像提交复用 Vault 锁、pending 恢复与 Raw 索引发布。

**正式页面**：以 Markdown 保存的可独立维护知识单元。新建无 project 的普通页面默认位于 `wiki/entities/systems/`，可用 `layout.entity_categories` 选择允许的实体分类；新建未注册分类需要确认。项目页面默认位于 `wiki/projects/<project>/`。历史 `wiki/global/`、`wiki/concepts/<domain>/` 与嵌套项目页面保持原地读写；`wiki/` 根目录及 `spec_path` 镜像保持隔离，服务不自动生成 `wiki/_index.md`。

**Fact**：正式页面 `## Facts` 下具有持久 `M-<number>` ID 的结构化知识值。更新或归档不复用已分配 ID；页面以持久 `P-<number>` 标识。

**来源关系**：页面或 Fact 对具体 Raw 文件与版本 hash 的引用。来源移除或 hash 变化必须经过写入校验；来源路径本身不证明内容当前有效。

## 接口与变更

**五工具 MCP**：v2 的公开工具精确集合：`wiki_recall`（相关检索）、`wiki_get`（精确读取）、`wiki_upsert`（事实变更）、`wiki_list`（范围枚举与状态）、`wiki_spec`（规范镜像维护）。

**一次调用提交**：无冲突、无需仲裁的正常页面变更可由一个 `wiki_upsert` 请求完成。服务端在锁内复验基线、执行原子事实提交并更新派生投影。

**硬冲突**：受保护字段变更、来源移除、事实值冲突、破坏性大幅缩减或高置信重复风险。硬冲突在写入前阻断，不可由普通确认计划绕过。

**确认计划**：服务端签发并绑定精确操作的短时确认许可。需要确认的生命周期或高影响操作先返回计划；调用方用 `confirm_plan_id` 确认，过期或基线变化时重新计划。

**页面迁移与合并**：`wiki_upsert` 的 `move_page` 保留页面和 Fact ID 并改写可解析的全库引用；`merge_pages` 将源页 Facts 与来源并入目标页，归档源页并阻断冲突事实。两者都必须先预览，再用 `confirm_plan_id` 提交。

**幂等请求**：带 `request_id` 的重复提交重放原有回执，不重复产生知识变更。计划确认与请求幂等相互独立。

## 派生与恢复

**派生索引**：由 Markdown 和 Raw 文件构建的可删除、可重建查询投影。统一的 `IndexStore` 管理 `active.sqlite3`、`raw.sqlite3`、`archive.sqlite3`；索引不是事实源。

**pending commit**：多文件提交中断后留下的恢复清单。`recover` 依据每个目标的基线、预期和当前 hash 判定继续或阻断，未知外部修改不得覆盖。

**操作审计**：`.llm-wiki/ops.jsonl` 中按操作 ID 与阶段去重的安全元数据，用来核对事实提交和投影状态；不替代页面内容备份。

**归档包**：`archives/bundles/YYYY/MM/<archive_id>/manifest.yaml` 描述的不可变页面及附件集合。v2 校验全部成员 hash 后才能读取、归档或恢复；有效 v1 包保持兼容。

**切换回滚**：切换前停止旧写入方并核对未闭合操作；回退前停止 v2 写入方，备份新增页面、Facts 和操作审计，逐笔对账后再恢复旧运行面。只还原旧快照会丢失增量知识。

**检索质量证据**：只有与当前 Vault 字节和版本身份匹配的 reviewed 数据集才能证明生产检索质量。仓库合成夹具只证明执行路径；真实 reviewed 语料当前为 **unproven**。

**离线 Lint**：直接扫描 Vault Markdown 的确定性只读诊断；不依赖索引，也不修改来源文件或派生数据库。

**Lint 修复计划**：`lint --emit-repair-plan` 输出确定性诊断对应的可审阅 `wiki_upsert` 草案。近重复合并仍需确认；事实冲突和矛盾边标记为人工裁定。`--out` 报告路径必须位于 Vault 之外。

**SimHash 五段桶**：把 64 位指纹切成五段形成候选桶。Hamming 距离不超过四时至少一段完全相同；候选仍须通过精确距离检查。
