"""Deterministic, read-only health checks for a Wiki Vault."""
from __future__ import annotations

from hashlib import sha256
import re
from collections import defaultdict
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Any

from common.entity_layout import DEFAULT_ENTITY_CATEGORIES, is_entity_category_slug
from common.privacy import Privacy, io_path
from common.privacy_policy import project_public_result
from engine.bulk import hamming_distance64, simhash64
from engine.index import documents, is_shared_script
from engine.markdown import Page, parse
from engine.mutations import fact_key
from retrieval.graph_edges import WIKILINK, PageLink, extract_page_links, frontmatter_values, resolve_wikilink
from retrieval.lexical_analyzer import normalize


def _bands(value: int) -> tuple[int, int, int, int, int]:
    unsigned = value & 0xFFFFFFFFFFFFFFFF
    return (
        (unsigned >> 51) & 0x1FFF, (unsigned >> 38) & 0x1FFF, (unsigned >> 25) & 0x1FFF,
        (unsigned >> 12) & 0x1FFF, unsigned & 0xFFF,
    )


def lint_vault(
    root: Path, *, contradictions: bool = False, emit_repair_plan: bool = False,
    entity_categories: tuple[str, ...] = DEFAULT_ENTITY_CATEGORIES,
) -> dict[str, Any]:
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
    if emit_repair_plan:
        warnings: list[dict[str, str]] = []
        known = set(entity_categories)
        entity_root = Privacy.path(root, "wiki/entities")
        warned_categories: set[str] = set()
        try:
            entity_root_info = io_path(entity_root).lstat()
        except FileNotFoundError:
            entity_root_info = None
        if entity_root_info is not None:
            Privacy.check_link(entity_root_info)
            if S_ISDIR(entity_root_info.st_mode):
                for directory in sorted(io_path(entity_root).iterdir()):
                    directory_info = io_path(directory).lstat()
                    Privacy.check_link(directory_info)
                    if S_ISDIR(directory_info.st_mode) and directory.name not in known:
                        category_path = f"wiki/entities/{directory.name}"
                        warnings.append({"kind": "unregistered_entity_category", "path": category_path})
                        warned_categories.add(category_path)
        for path in sorted(pages):
            parts = path.split("/")
            if len(parts) == 3 and parts[:2] == ["wiki", "global"]:
                warnings.append({"kind": "legacy_global_page", "path": path})
            if len(parts) >= 4 and parts[:2] == ["wiki", "concepts"]:
                warnings.append({"kind": "nested_concept_page", "path": path})
            if len(parts) >= 5 and parts[:2] == ["wiki", "projects"]:
                warnings.append({"kind": "nested_project_page", "path": path})
            if (len(parts) >= 4 and parts[:2] == ["wiki", "entities"]
                    and is_entity_category_slug(parts[2]) and parts[2] not in known):
                category_path = f"wiki/entities/{parts[2]}"
                if category_path not in warned_categories:
                    warnings.append({"kind": "unregistered_entity_category", "path": category_path})
                    warned_categories.add(category_path)
        brief = Privacy.path(root, "wiki/memories/brief.md")
        try:
            brief_info = io_path(brief).lstat()
        except FileNotFoundError:
            brief_info = None
        if brief_info is not None:
            Privacy.check_link(brief_info)
            if S_ISREG(brief_info.st_mode):
                from retrieval.lexical_analyzer import tokens

                if len(tokens(io_path(brief).read_text(encoding="utf-8"))) > 200:
                    warnings.append({"kind": "memory_brief_over_200_tokens", "path": "wiki/memories/brief.md"})

        repair_plan: list[dict[str, Any]] = []
        candidate_by_stem: dict[str, list[str]] = defaultdict(list)
        candidate_by_name: dict[str, list[str]] = defaultdict(list)
        for path in pages:
            candidate_by_stem[Path(path).stem.casefold()].append(path)
            page = pages[path]
            title = page.metadata.get("title")
            aliases = page.metadata.get("aliases", [])
            for name in ([title] if isinstance(title, str) else []) + (aliases if isinstance(aliases, list) else []):
                if isinstance(name, str) and (alias_key := normalize(name)):
                    candidate_by_name[alias_key].append(path)
        contents = {doc.path: doc.data.decode("utf-8") for doc in docs}
        doc_hashes = {doc.path: sha256(doc.data).hexdigest() for doc in docs}
        for broken_link in result.get("broken_wikilinks", []):
            target = broken_link["target"]
            candidates = sorted(set(candidate_by_stem.get(Path(target).stem.casefold(), [])
                                    + candidate_by_name.get(normalize(Path(target).stem), [])))
            if len(candidates) != 1:
                continue
            path = broken_link["path"]
            replacement = f"[[{candidates[0][:-3]}"
            updated, count = re.subn(r"\[\[" + re.escape(target) + r"(?=[#|\]])",
                                     replacement, contents[path])
            if not count:
                continue
            repair_plan.append({"kind": "broken_wikilink", "confidence": "high", "source_path": path,
                                "target_path": candidates[0], "tool": "wiki_upsert", "ops": [{
                                    "op": "upsert_page", "path": path,
                                    "content": updated,
                                    "expected_hash": doc_hashes[path],
                                }]})
        for duplicate in result.get("near_duplicates", []):
            keeper, source = duplicate["pages"]
            repair_plan.append({"kind": "near_duplicate", "confidence": "high", "source_paths": [keeper, source],
                                "tool": "wiki_upsert", "ops": [{
                                    "op": "merge_pages", "path": keeper, "from_pages": [source],
                                    "content": contents[keeper], "expected_hash": doc_hashes[keeper],
                                    "expected_source_hashes": {source: doc_hashes[source]},
                                }]})
        for orphan in result.get("orphaned_superseded_by", []):
            path = orphan["path"]
            repair_plan.append({"kind": "orphaned_superseded_by", "confidence": "high", "source_path": path,
                                "tool": "wiki_upsert", "ops": [{
                                    "op": "upsert_page", "path": path,
                                    "content": contents[path], "expected_hash": doc_hashes[path],
                                    "frontmatter_patch": {"superseded_by": None},
                                }]})
        for conflict in result.get("fact_conflicts", []):
            repair_plan.append({"kind": "fact_conflict", "manual_review": "human_arbitration_required",
                                "source_paths": sorted({fact["path"] for fact in conflict["facts"]})})
        for edge in result.get("contradiction_edges", []):
            repair_plan.append({"kind": "contradiction_edge", "manual_review": "human_arbitration_required",
                                "source_paths": edge["pages"]})
        for warning in warnings:
            recommendations = {
                "legacy_global_page": "Consider moving the page to wiki/entities/<category>/ or a flat project page.",
                "nested_concept_page": "Consider flattening the page into wiki/entities/<category>/.",
                "nested_project_page": "Consider flattening the page into wiki/projects/<project>/.",
                "unregistered_entity_category": "Register this category in layout.entity_categories or review its pages.",
                "memory_brief_over_200_tokens": "Consider shortening the memory brief below 200 tokens.",
            }
            if recommendation := recommendations.get(warning["kind"]):
                repair_plan.append({"kind": "layout_convergence", "confidence": "review",
                                    "source_path": warning["path"], "recommendation": recommendation})
        result["layout_warnings"] = warnings
        result["repair_plan"] = repair_plan
    return project_public_result(result, vault_root=root)
