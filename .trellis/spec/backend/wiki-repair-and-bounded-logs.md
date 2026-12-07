# Wiki Repair and Bounded Log Contracts

## 审计的 Wiki 修复生命周期

### 1. 范围 / 触发条件

- 当 lint 发现生成页来源缺失、陈旧生成页需要归档，或手工页存在可确定的断链候选
  时，必须使用两阶段修复协议。
- `wiki_lint` 保持只读；任何页面写入、归档、索引刷新和审计都属于显式 apply
  阶段。
- `raw/` 是不可变来源边界。修复代码只能读取其内容和哈希，不能写入、移动或删除。

### 2. 签名

```python
prepare_wiki_repair(
    vault_root: str | Path,
    *,
    migrations: Mapping[str, str] | None = None,
    today: date | None = None,
) -> RepairPlan

apply_wiki_repair(
    vault_root: str | Path,
    plan: RepairPlan,
    selected_action_ids: Sequence[str],
    *,
    generated_replacements: Mapping[str, str] | None = None,
) -> ApplyReport
```

### 3. 契约

- `RepairAction` 必须包含稳定 `action_id`、`kind`、`page_path`、
  `expected_hash`、`evidence`、`writes` 和 `requires_selection`。
- 自动来源重定位只接受唯一的内容哈希、稳定来源 ID 或显式迁移映射；普通 repair
  流程不能根据文件名或目录名猜测来源。
- `relink_source` 必须接收已经生成并验证的完整替代页文本；只有替代页仍为
  `generated: true`、正文非空、旧来源已移除且新来源存在时，才可原子替换。
- `archive_generated` 只允许将活动 `wiki/` 页面移动到
  `wiki/archives/stale/YYYY/MM/DD/`，并写入原路径、原因、时间和原哈希元数据。
- `suggest_manual_link` 永远只生成 diff；只有显式升级为
  `rewrite_manual_link`、选中 action 且页面哈希未变化时才能写入。
- `ApplyReport` 必须区分 `applied`、`rejected`、`skipped`，报告索引刷新结果，
  并保证 `raw_writes == 0`。所有结果在索引刷新和 wiki 日志维护前写入
  `.llm-wiki/repair-audit.jsonl`。

### 4. 校验与错误矩阵

| 条件 | 必须结果 |
|---|---|
| action 路径不在活动 `wiki/`，或预计写集进入 `raw/` | `unsafe_write_path` |
| 页面不存在或当前哈希与 `expected_hash` 不同 | `page_missing` / `page_changed` |
| 选中的 ID 不属于 plan | `unknown_action_id`，并写审计 |
| 生成页替代文本缺失、无效或未声明新来源 | `replacement_generation_required` / `replacement_generation_invalid` / `replacement_source_validation_failed` |
| 手工建议未显式升级 | `manual_rewrite_not_explicit` |
| 手工目标在 apply 时已不存在 | `manual_target_missing` |
| 索引刷新或 wiki 日志失败 | 保留已完成 action 和其审计，返回部分失败 |
| raw 树哈希在 apply 前后变化 | `raw_unchanged == false` 且报告失败 |

### 5. Good / Base / Bad Cases

- Good：唯一 source hash 命中新 raw 文件，调用方提供通过验证的替代生成页，apply
  原子替换并刷新索引。
- Base：无来源生成页生成可选择的归档 action；未选择时页面零写入且记录
  `skipped`。
- Bad：仅文件名相似、多候选、替代页仍引用旧来源、页面已变化，均不得写入。
- 一次性 source namespace 归档例外：模糊匹配只能由专用脚本执行，并把不确定结果
  标记为 `review_required`，不能把猜测结果当作普通 repair 的确定证据。

### 6. 必需测试

- parser fixture 同时覆盖 fenced code、inline code、多反引号、转义与普通正文，
  并断言 lint 与 query graph 消费同一 token 集。
- repair 测试覆盖唯一哈希/稳定 ID/显式迁移、多候选拒绝、归档冲突后缀、页面哈希
  冲突、手工 diff 与显式升级、替代页验证、未知/跳过 action 审计。
- 注入索引刷新和 wiki 日志 `OSError`，断言已应用 action 不回滚且 repair audit
  仍存在。
- 每条成功和失败路径都比较 raw 树哈希，断言内容完全不变。

### 7. Wrong vs Correct

```python
# Wrong：根据名称猜测来源并直接改生成页 frontmatter。
page.frontmatter["sources"] = [similar_filename]

# Correct：prepare 只生成有确定证据的 action；apply 复核哈希、路径和替代页。
plan = prepare_wiki_repair(root, migrations=approved_migrations)
report = apply_wiki_repair(
    root,
    plan,
    selected_action_ids=[action.action_id],
    generated_replacements={action.action_id: validated_generated_page},
)
```

---

## 有界的生成日志与索引投影

### 1. Scope / Trigger

- 当修改 `wiki_log.append_log_entry`、`wiki_index.refresh_indexes`、`wiki_lint`
  页大小限制或 `wiki_query` 的结构页过滤时，必须遵守本契约。
- `raw/` 是只读来源；容量治理只能写入 `wiki/` 及其归档，不得借由删改 raw
  内容来缩减页面。

### 2. Signatures

```python
def utf8_size(text: str) -> int: ...
def partition_rendered_units(
    units: Iterable[str], header: str, footer: str = "",
    target_bytes: int = TARGET_PAGE_BYTES, max_units: int | None = None,
) -> tuple[list[list[str]], list[str]]: ...

def split_text_by_utf8(
    text: str, header: str, footer: str = "",
    target_bytes: int = TARGET_PAGE_BYTES,
) -> list[str]: ...

def append_log_entry(vault_root: str | Path, entry: WikiLogEntry) -> dict[str, object]: ...
def refresh_indexes(vault_root: str | Path) -> dict[str, Any]: ...
```

### 3. Contracts

- `HARD_PAGE_BYTES=200_000` 是 lint 的默认硬限制，所有生成器使用
  `TARGET_PAGE_BYTES=180_000` 留出渲染安全余量；不得重新硬编码独立阈值。
- 普通日志轮转以完整渲染单元分页，不能把活动日志的一条记录拆散；如果单条记录的
  归档详情本身超过安全页大小，归档 writer 必须使用 `split_text_by_utf8` 按 UTF-8
  安全边界拆成多个 Markdown 分卷，每卷保留 frontmatter、前后卷链接和总索引链接。
- 超过活动日志预算、但仍可放进硬限制归档页的单条日志，必须写详情归档并在活动
  日志中保留有效摘要链接；`archive_rel` 必须指向实际已创建的文件。
- 归档分卷和索引使用 vault-relative Obsidian wikilink，所有生成页的 UTF-8 字节数
  不得超过 `TARGET_PAGE_BYTES`（同时不得超过 `HARD_PAGE_BYTES`）；既有
  `archives/log/**` 文件必须进入总索引，不能回写已退役的 `wiki/archives/**`。
- active index、raw index 和 archive index 都是可重建 projection，不得把正文或
  queue state 写进索引；退役 namespace 只能由 archive index 暴露。

### 4. Validation & Error Matrix

| 条件 | 必须行为 |
|---|---|
| 归档页头/导航本身无法放入安全页 | 返回 `log_entry_too_large`，活动日志保持原记录集合 |
| 生成导航或归档索引目标是手工页 | 返回或保留 `manual_page_exists`，零覆盖 |
| 暂存写入失败或逐页替换失败 | 抛出原始 I/O 错误，并恢复原导航页集合 |
| 单个归档 Markdown 超过 target 或 hard limit | 按 UTF-8 安全边界拆成可导航分卷；不可容纳页包装时才失败 |
| 退役 namespace 进入 active 查询候选 | 排除；仅显式 `scope=archive` 可见 |

### 5. Good / Base / Bad Cases

- Good：active、raw、archive 三个 projection 分离构建，active 不含退役 namespace，
  archive scope 仍能查询已提交 bundle 的历史 payload。
- Base：201 条短日志按 200/100 条阈值归档；两条未达条目阈值但合计超预算的长
  日志也按完整 block 轮转。
- Bad：把 archive payload 混入 active index、用 stale vector projection 阻断 bundle
  提交，或在 projection 刷新失败时回写 raw 文件。

### 6. Tests Required

- 覆盖中文多字节容量、条目阈值、字节阈值、可分卷与包装不可容纳的超大单条，以及
  主日志、归档页和归档索引无 `oversized_page`；断言每个分卷的前后链接、总索引
  链接和既有 `archives/log/**` 入口均可由 Obsidian 打开。
- 构建 active/raw/archive projection，断言 retired namespace 只在 archive scope 出现，
  重建结果稳定且 raw 树逐字节不变。
- 注入 archive commit、attachment 校验或 projection 刷新失败，断言页面回滚边界和
  已提交 bundle 的不可变性。

### 7. Wrong vs Correct

```python
# Wrong: 超大归档只截断正文或把已写入的半页暴露给 Obsidian。
if len(text) > 200_000:
    text = text[:200_000]  # 丢失后续正文
target.replace(previous)

# Correct: 普通单元保持完整；超大的单个归档详情按 UTF-8 边界分卷，先批量准备
# 全部页面和导航，再一次性替换，并把链接写入顶层 archives 总索引。
pages, oversized = partition_rendered_units(units, header, target_bytes=TARGET_PAGE_BYTES)
if oversized:
    archive_volumes(split_text_by_utf8(oversized[0], header, footer, TARGET_PAGE_BYTES))
replace_all_or_restore(staged_navigation_pages)
```
