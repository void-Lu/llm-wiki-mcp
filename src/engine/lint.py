"""Deterministic, read-only health checks for a Wiki Vault."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from common.privacy_policy import project_public_result
from engine.bulk import hamming_distance64, simhash64
from engine.index import documents, is_shared_script
from engine.markdown import Page, parse
from engine.mutations import fact_key
from retrieval.graph_edges import WIKILINK, PageLink, extract_page_links, frontmatter_values, resolve_wikilink


def _bands(value: int) -> tuple[int, int, int, int, int]:
    unsigned = value & 0xFFFFFFFFFFFFFFFF
    return (
        (unsigned >> 51) & 0x1FFF, (unsigned >> 38) & 0x1FFF, (unsigned >> 25) & 0x1FFF,
        (unsigned >> 12) & 0x1FFF, unsigned & 0xFFF,
    )


def lint_vault(root: Path, *, contradictions: bool = False) -> dict[str, Any]:
    docs = [doc for doc in documents(root, "active") if doc.path.endswith(".md") and not is_shared_script(doc.path)]
    pages: dict[str, Page] = {doc.path: parse(doc.data.decode("utf-8")) for doc in docs}
    by_id = {page.page_id: path for path, page in pages.items() if page.page_id}
    by_stem: dict[str, list[str]] = defaultdict(list)
    for path in pages:
        by_stem[Path(path).stem.casefold()].append(path)

    links = {path: extract_page_links(path, page.body, page.metadata, root=root) for path, page in pages.items()}
    def resolve(item: PageLink) -> str:
        return by_id.get(item.dst, "") or resolve_wikilink(item, pages, by_stem)

    retired_statuses = {"superseded", "deprecated"}
    superseded = {
        target for path, items in links.items() for item in items if item.kind == "supersedes"
        if pages[path].metadata.get("status", "active") not in retired_statuses
        if (target := resolve(item))
    }
    current_paths = sorted(path for path, page in pages.items()
                           if page.metadata.get("status", "active") not in retired_statuses and path not in superseded)

    facts: dict[tuple[str, str, str], list[dict[str, str]]] = defaultdict(list)
    for path in current_paths:
        page = pages[path]
        for fact in page.facts:
            if fact.status == "active":
                facts[fact_key(page, fact.data)].append({"path": path, "id": fact.short_id, "value": fact.data["value"]})
    fact_conflicts = []
    for key, entries in sorted(facts.items()):
        if len({entry["value"] for entry in entries}) > 1:
            fact_conflicts.append({
                "facts": [{"path": entry["path"], "id": entry["id"]}
                          for entry in sorted(entries, key=lambda row: (row["path"], row["id"]))],
            })

    contradiction_edges: set[tuple[str, str]] = set()
    for path in current_paths:
        for item in links[path]:
            if item.kind != "contradicts":
                continue
            target = resolve(item)
            if target in current_paths and target != path:
                contradiction_edges.add((min(path, target), max(path, target)))

    buckets: list[dict[int, set[int]]] = [defaultdict(set) for _ in range(5)]
    hashes: list[int] = []
    similar_pairs: set[tuple[str, str]] = set()
    for index, path in enumerate(current_paths):
        body = pages[path].visible_body()
        value = simhash64(body)
        hashes.append(value)
        if not body.strip() or not any(line.strip() and not line.lstrip().startswith("#") for line in body.splitlines()):
            continue
        possible = set().union(*(buckets[band][part] for band, part in enumerate(_bands(value))))
        for prior in possible:
            if hamming_distance64(value, hashes[prior]) <= 4:
                similar_pairs.add((current_paths[prior], path))
        for band, part in enumerate(_bands(value)):
            buckets[band][part].add(index)

    from engine.files import scan

    raw_base = root.as_posix().rstrip("/") + "/"
    raw_paths = {file.as_posix().removeprefix(raw_base).casefold() for file in scan(root, "raw", "*.md")}
    broken: list[dict[str, str]] = []
    orphaned: set[tuple[str, str]] = set()
    for path, page in pages.items():
        for item in links[path]:
            if item.kind == "supersedes" and not resolve(item):
                orphaned.add((path, item.dst))
        for target in frontmatter_values(page.metadata.get("superseded_by")):
            if not isinstance(target, str):
                continue
            targets = extract_page_links(path, "", {"supersedes": target}, root=root)
            if not any(resolve(item) for item in targets):
                orphaned.add((path, target))

    for path in current_paths:
        for item in links[path]:
            if item.kind == WIKILINK and not resolve(item) and not any(
                target.casefold() in raw_paths for target in item.dst_paths
            ):
                broken.append({"path": path, "target": item.dst})

    result: dict[str, Any] = {
        "ok": True,
        "fact_conflicts": fact_conflicts,
        "contradiction_edges": [{"pages": list(pair)} for pair in sorted(contradiction_edges)],
        "near_duplicates": [{"pages": list(pair)} for pair in sorted(similar_pairs)],
        "broken_wikilinks": sorted(broken, key=lambda row: (row["path"], row["target"])),
        "orphaned_superseded_by": [
            {"path": path, "target": target} for path, target in sorted(orphaned)
        ],
    }
    if contradictions:
        result = {"ok": True, "fact_conflicts": result["fact_conflicts"],
                  "contradiction_edges": result["contradiction_edges"]}
    return project_public_result(result, vault_root=root)
