# Recall and read

Use `wiki_recall(query=...)` to find evidence. Send 2–3 concise multilingual or synonymous variants for meaning-based questions. When searching for an exact field name, error code, or API identifier, include one short query containing only that identifier.

Use `scope`, `project`, and `path_prefix` to narrow retrieval. `raw_fallback` defaults to `auto`; set it to `true` only with `scope="active"`. For `scope="raw"` or `scope="archive"`, omit `raw_fallback` or set it to `false`. Choose `compact` for a short answer and `json` when downstream processing needs structured fields; set `budget` to fit the task.

Use `wiki_list` for exact path inventory and filters (`scope`, `path_prefix`, `project`, `type`, `page_size`). Set `include_status=true` for index freshness and layout metadata such as `index_fresh` and `entity_categories`; continue with the returned offset.

Read selected pages with `wiki_get(target=..., budget=...)`. For more content, continue with the returned `content_hash` and byte `offset`; stop if the hash no longer matches. Cite only retrieved `P-` and `M-` IDs.

For directory inventories, use `wiki_list(format="compact")` with a `path_prefix`
or `page_size` of 20–50. Follow `next_offset` to continue. Use the default
`format="json"` for `content_hash` and the complete metadata fields. For recall
and get, start with an 8,000–16,000 byte budget when needed. Use get pagination
to read larger pages within the tool budget.
