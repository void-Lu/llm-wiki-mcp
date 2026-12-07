# 页面 H1 标题注入

### 1. 范围 / 触发条件

- 修改 `wiki_io.prepare_wiki_page`、`note_writer.save_obsidian_note` 或任何把
  Markdown body 落盘为 Wiki 页面的 writer 时，必须遵守本契约。
- 管理员 repair/迁移模块的 body 读取只用于识别和校验，不得把外部正文重新写入页面。

### 2. 签名

```python
# wiki/wiki_io.py
def strip_leading_h1(body: str) -> str: ...
def prepare_wiki_page(
    vault_root, page: WikiPage, *, overwrite_generated_only=True,
    allow_navigation_index=False,
) -> PreparedWikiPage: ...

# wiki/note_writer.py
def save_obsidian_note(..., content: str, ...) -> dict: ...
```

### 3. 契约

- 页面 H1 由 writer 根据 frontmatter `title` 注入，格式固定为
  `---\n<frontmatter>\n---\n\n# {title}\n\n{body}`；`title` 是页面标题的唯一来源。
- `prepare_wiki_page` is the sole owner of display redaction and `redacted_count`
  for formal page preparation. `save_obsidian_note` composes the raw title,
  body, and frontmatter, performs only the filename privacy preflight needed for
  a default title-derived path, then consumes the prepared result; it must not
  duplicate page redaction or count redactions itself.
- `redacted_count` compares title/body display text only. The title is mirrored
  into frontmatter and must not be counted a second time through that mapping.
- 调用方传入的 body **不应**以 `# 标题` 开头。writer 通过 `strip_leading_h1`
  防御性剥离 body 开头的 H1（仅当首个非空行以 `# ` 开头时剥离，并去掉其后紧跟的空行），
  再注入规范 H1，避免重复 H1。
- `strip_leading_h1` 只剥离开头的 H1；body 中间的 H1、H2 及以下标题一律保留；
  无开头 H1 时原样返回。
- `prepare_wiki_page` 对 body 先 `strip_leading_h1` 再 `.strip()`；
  `save_obsidian_note` 对脱敏后的 `redacted_content` 调用 `strip_leading_h1`。

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| body 以 `# x` 开头 | 落盘只有一个 H1，来自 frontmatter `title` |
| body 不以 H1 开头 | 落盘只有一个注入的 H1，body 原样保留 |
| body 首个非空行是 H2 或正文 | 不剥离，落盘只有一个注入的 H1 |
| body 中间出现 H1 | 保留，不视为重复 |

### 5. Good / Base / Bad Cases

- Good: `body="# 标题\n\n正文"` 与 `body="正文"` 落盘后都只有一行 `# 标题`。
- Base: `body="\n\n# 标题\n\n\n正文"` 被规整为单 H1 + 正文。
- Bad: writer 无条件 `f"# {title}\n\n{body}"`，body 自带 H1 时出现两个 H1。

### 6. Tests Required

- `strip_leading_h1` 单元：剥离开头 H1、保留 H2/中间 H1、无 H1 原样返回；
  `prepare_wiki_page` 单元覆盖渲染后的单一 H1。
- `tests/helpers.write_test_page` 冒烟测试与 `save_obsidian_note` 各一个集成测试：
  传入带 H1 的 body，断言落盘只有一个 H1。
- Run focused suite, full `python -m pytest`, and `ruff check src/`.

### 7. Wrong vs Correct

```python
# Wrong: 无条件注入 H1，body 自带 H1 时产生重复。
text = f"---\n{yaml_text}\n---\n\n# {title}\n\n{body.strip()}\n"

# Correct: 先剥离 body 开头 H1，再注入规范 H1。
text = f"---\n{yaml_text}\n---\n\n# {title}\n\n{strip_leading_h1(body).strip()}\n"
```
