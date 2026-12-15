# Recall and read

Use `wiki_recall(query=...)` to find evidence. Send 2–3 concise multilingual or synonymous variants for meaning-based questions. When searching for an exact field name, error code, or API identifier, include one short query containing only that identifier.

Use `scope`, `project`, and `path_prefix` to narrow retrieval. `raw_fallback` defaults to `auto`; set it to `true` only with `scope="active"`. For `scope="raw"` or `scope="archive"`, omit `raw_fallback` or set it to `false`. Choose `compact` for a short answer and `json` when downstream processing needs structured fields; set `budget` to fit the task.

Use `wiki_list` for exact path inventory and filters (`scope`, `path_prefix`, `project`, `type`, `page_size`). Set `include_status=true` for index freshness and layout metadata such as `index_fresh` and `entity_categories`; continue with the returned offset.

Read selected pages with `wiki_get(target=..., budget=...)`. Its default budget is 12,000 bytes; request 32,000–64,000 for a large page to reduce paging. `wiki_recall` defaults to 1,800 bytes in compact format and 4,000 bytes in JSON; for larger result sets, pass 8,000–32,000 as needed. Every request is capped at 64,000 bytes. For more page content, continue with the returned `content_hash` and byte `offset`; stop if the hash no longer matches. Cite only retrieved `P-` and `M-` IDs.
