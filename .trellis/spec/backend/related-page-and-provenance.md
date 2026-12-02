# Wiki related-page references and raw provenance

### 1. Scope / Trigger

- This contract applies when an agent adopts pages returned by `wiki_query` and
  passes them to `wiki_write_note` or `wiki_update`.
- Wiki-to-Wiki relationships belong in the body as `[[wikilinks]]`; raw source
  provenance belongs in frontmatter. The writer must not infer an adoption set
  or retain session state.

### 2. Signatures

```python
wiki_write_note(
    ..., related_pages: list[dict[str, str]] | None = None,
    sources: list[str] | None = None,
) -> dict[str, Any]

wiki_update(
    ..., related_pages: list[dict[str, str]] | None = None,
) -> dict[str, Any]

build_reference_section(
    root: str | Path,
    body: str,
    related_pages: Sequence[Mapping[str, Any]] | None,
) -> tuple[str, list[dict[str, str]]]
```

### 3. Contracts

- `related_pages` accepts existing vault-relative `wiki/**/*.md` files. The
  generated target is the POSIX path without `.md`; an empty title falls back
  to the file stem. The section is `## 参考来源` and is appended to the body.
- Targets are deduplicated case-insensitively against each other and against
  wikilinks already present in the body. If no new target remains, no empty
  section is appended.
- `sources` on `wiki_write_note` is written to frontmatter only after all declared,
  vault-relative `raw/sources/**` files pass the shared resolver. Any invalid entry fails the
  entire write; `wiki_update` uses the same fail-closed resolver for its
  `incoming_frontmatter.sources` channel. Chat-derived pages keep their `chat_derived` and
  `chat_sources` contract and also record the actual raw hash.
- `preview` and `apply` must build the same incoming body so the preview diff
  and the applied page contain identical reference sections.
- Invalid `related_pages` entries are skipped without blocking the main write. Invalid explicit
  `sources` are not skippable: they fail before page/dependency writes with a stable code.
  Successful results expose related-page skip warnings and verified `source_hashes`.

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| Path escapes the vault or contains an unsafe Windows segment | Skip with `path_escape` or the existing path-component code |
| Related path is outside `wiki/`, missing, or not `.md` | Skip with `path_not_allowed`, `not_found`, or `not_markdown` |
| `raw/sources/**` is passed as a related page | Skip with `raw_source_use_sources` and keep the write successful |
| Source path is outside `raw/sources/**`, missing, or a directory | Fail before page/dependency writes with a stable source code |
| All related targets already exist in the body | Do not append `## 参考来源` |
| A related page has no title | Use the file stem as the wikilink alias |

### 5. Good / Base / Bad Cases

- Good: `{"path": "wiki/concepts/a.md", "title": "A"}` produces
  `[[wiki/concepts/a|A]]`, is visible in preview diff, and is included in the
  applied page.
- Base: one valid and one invalid Wiki related page skips only the invalid related
  entry; one valid and one invalid explicit raw source fails the whole operation.
- Bad: accepting a raw path as a Wiki link, resolving a path outside the vault,
  or appending a second empty `## 参考来源` section.

### 6. Tests Required

- Unit-test path safety, raw-path redirection, title fallback, case-insensitive
  duplicate targets, body duplicate targets, and empty-section suppression.
- Test `wiki_write_note` frontmatter and warning fields, `wiki_update` preview
  and apply equivalence, MCP schema/argument forwarding, and chat-derived
  provenance preservation.
- Test single-handle ingest replacement/delete/identity drift, source path categories,
  source hash/dependency freshness, and legacy page review state.
- Regress `wiki_query` graph expansion from a full `wiki/**` wikilink target.
- Run the focused suite, full `python -m pytest`, and `ruff check src/`.

### 7. Wrong vs Correct

```python
# Wrong: mix raw provenance into the Wiki body or guess citations from session state.
body += "\n- [[raw/sources/reference.txt]]"

# Correct: the caller selects adopted citations and the service validates each boundary.
body, skipped = build_reference_section(root, body, related_pages)
resolved = SourceProvenanceResolver(root).resolve_many(sources)
frontmatter["sources"] = [item.relative_path for item in resolved]
frontmatter["source_hashes"] = {item.relative_path: item.sha256 for item in resolved}
```
