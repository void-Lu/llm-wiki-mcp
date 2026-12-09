"""Plan deterministic page moves and merges against a Vault snapshot."""

from __future__ import annotations

import json
import posixpath
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote

from common.privacy import Privacy
from common.privacy_policy import redact_storage_value
from engine.archive import plan_archive
from engine.files import EngineError, digest
from engine.index import documents, is_shared_script
from engine.markdown import Page, parse, render, render_fact, sections
from engine.mutations import Batch, SYSTEM_FIELDS, _validate_final, fact_key, references, spec_path, validate_ordinary_page_path
from retrieval.graph_edges import WIKILINK, extract_page_links, resolve_wikilink
from wiki.wikilinks import code_ranges, format_wikilink, is_markdown_table_row_at, iter_wikilinks, split_wikilink_inner

RELATIONS = ("supersedes", "superseded_by", "contradicts", "extends", "related_objects")
_MARKDOWN_LINK = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)]+)\)")
_PAGE_ID = re.compile(r"P-[0-9]+")


def _snapshot(root: Path) -> tuple[dict[str, bytes], dict[str, Page], dict[str, str]]:
    raw = {doc.path: doc.data for doc in documents(root, "active") if not is_shared_script(doc.path)}
    pages = {path: parse(data.decode()) for path, data in raw.items()}
    ids = {page.page_id: path for path, page in pages.items() if page.page_id}
    if len(ids) != sum(page.page_id is not None for page in pages.values()):
        raise EngineError("duplicate_id")
    fact_ids = [fact.short_id for page in pages.values() for fact in page.facts]
    if len(fact_ids) != len(set(fact_ids)):
        raise EngineError("duplicate_id")
    return raw, pages, ids


def _source_path(root: Path, op: dict[str, Any], pages: dict[str, Page], ids: dict[str, str]) -> str:
    if path := op.get("path"):
        normalized = Privacy.path(root, path).relative_to(root).as_posix()
        if normalized not in pages:
            raise EngineError("content_not_found")
        return normalized
    if page_id := op.get("page_id"):
        if page_id not in ids:
            raise EngineError("content_not_found")
        return ids[page_id]
    raise EngineError("invalid_operation_fields")


def _source_values(page: Page) -> list[str]:
    values = page.metadata.get("sources", [])
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise EngineError("invalid_sources")
    return values


def _resolve(rel: str, target: str, pages: dict[str, Page], root: Path) -> str:
    link = next((item for item in extract_page_links(rel, f"[[{target}]]", {}, root=root)
                 if item.kind == WIKILINK), None)
    if link is None:
        return ""
    by_stem: dict[str, list[str]] = {}
    for path in pages:
        by_stem.setdefault(PurePosixPath(path).stem.casefold(), []).append(path)
    return resolve_wikilink(link, pages, by_stem)


def _path_lookup(paths: set[str]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    ambiguous: set[str] = set()
    for path in sorted(paths):
        key = path.casefold()
        if key in lookup and lookup[key] != path:
            ambiguous.add(key)
        else:
            lookup[key] = path
    for key in ambiguous:
        lookup.pop(key)
    return lookup


def _resolve_markdown(rel: str, target: str, lookup: dict[str, str]) -> str:
    decoded = unquote(target).replace("\\", "/")
    if decoded.startswith("/"):
        candidate = decoded.lstrip("/")
    elif decoded.startswith("wiki/"):
        candidate = decoded
    else:
        candidate = posixpath.join(posixpath.dirname(rel), decoded)
    candidate = posixpath.normpath(candidate)
    if candidate == "." or candidate == ".." or candidate.startswith("../"):
        return ""
    for path in (candidate, candidate + ".md" if not candidate.endswith(".md") else candidate):
        if resolved := lookup.get(path.casefold()):
            return resolved
    return ""


@dataclass(frozen=True)
class _RewriteContext:
    root: Path
    pages: dict[str, Page]
    ids: dict[str, str]
    moved: dict[str, str]
    merged_ids: dict[str, str]
    target_path: str
    post_pages: dict[str, Page]
    pre_lookup: dict[str, str]
    post_lookup: dict[str, str]
    post_stems: Counter[str]

    @classmethod
    def create(
        cls, root: Path, pages: dict[str, Page], ids: dict[str, str], moved: dict[str, str],
        merged_ids: dict[str, str], target_path: str,
    ) -> _RewriteContext:
        post_pages = {path: page for path, page in pages.items() if path not in moved}
        for path, target in moved.items():
            post_pages.setdefault(target, pages[path])
        post_paths = set(post_pages)
        return cls(root, pages, ids, moved, merged_ids, target_path, post_pages, _path_lookup(set(pages)),
                   _path_lookup(post_paths),
                   Counter(PurePosixPath(path).stem.casefold() for path in post_paths))


def _mapped_value(value: str, rel: str, context: _RewriteContext) -> tuple[str, bool]:
    wrapped = value.startswith("[[") and value.endswith("]]")
    if wrapped:
        link_target, alias, _ = split_wikilink_inner(value[2:-2])
    else:
        link_target, alias = value, None
    if link_target in context.merged_ids:
        new = context.merged_ids[link_target]
        return (f"[[{new}{'|' + alias if alias else ''}]]" if wrapped else new), True
    resolved = (context.ids.get(link_target) if _PAGE_ID.fullmatch(link_target)
                else _resolve(rel, link_target, context.pages, context.root))
    if resolved not in context.moved:
        if (rel in context.moved and resolved and not _PAGE_ID.fullmatch(link_target)
                and link_target.startswith(("./", "../"))
                and _resolve(context.moved[rel], link_target, context.post_pages, context.root) != resolved):
            base = resolved if link_target.casefold().endswith(".md") else resolved[:-3]
            return (f"[[{base}{'|' + alias if alias else ''}]]" if wrapped else base), True
        return value, False
    mapped = context.moved[resolved]
    if _PAGE_ID.fullmatch(link_target):
        return value, True
    same_stem = PurePosixPath(resolved).stem.casefold() == PurePosixPath(mapped).stem.casefold()
    if (context.target_path not in context.pages and "/" not in link_target and same_stem
            and context.post_stems[PurePosixPath(mapped).stem.casefold()] == 1):
        return value, True
    base = mapped if link_target.casefold().endswith(".md") else mapped[:-3]
    new = f"[[{base}{'|' + alias if alias else ''}]]" if wrapped else base
    return new, True


def _is_target_reference(value: str, rel: str, context: _RewriteContext) -> bool:
    target = value
    if target.startswith("[[") and target.endswith("]]"):
        target, _, _ = split_wikilink_inner(target[2:-2])
    paths = {context.target_path, *context.moved}
    ids = set(context.merged_ids) | {page_id for page_id, path in context.ids.items() if path == context.target_path}
    if target in ids:
        return True
    normalized = target.removeprefix("/").casefold()
    for path in paths:
        if normalized in {path.casefold(), path[:-3].casefold()}:
            return True
    resolved = (context.ids.get(target) if _PAGE_ID.fullmatch(target)
                else _resolve(rel, target, context.pages, context.root))
    if resolved == context.target_path or resolved in context.moved:
        return True
    return ("/" not in target and len([path for path in paths
                                      if PurePosixPath(path).stem.casefold() == target.casefold()]) == 1)


def _relation_key(value: str, rel: str, context: _RewriteContext) -> str:
    target = value
    if target.startswith("[[") and target.endswith("]]"):
        target, _, _ = split_wikilink_inner(target[2:-2])
    if resolved := (context.ids.get(target) if _PAGE_ID.fullmatch(target)
                    else _resolve(rel, target, context.pages, context.root)):
        return resolved.casefold()
    return target.removeprefix("/").removesuffix(".md").casefold()


def _rewrite_body(body: str, rel: str, context: _RewriteContext) -> tuple[str, bool]:
    tokens = list(iter_wikilinks(body))
    pieces: list[str] = []
    cursor = 0
    changed = False
    for token in tokens:
        pieces.append(body[cursor:token.start])
        target, alias = token.target, token.alias
        mapped, hit = _mapped_value(target, rel, context)
        if hit and mapped != target:
            pieces.append(format_wikilink(mapped, alias, in_table=is_markdown_table_row_at(body, token.start)))
            changed = True
        else:
            pieces.append(body[token.start:token.end])
        cursor = token.end
    pieces.append(body[cursor:])
    rewritten = "".join(pieces)
    ranges = code_ranges(rewritten)
    output: list[str] = []
    cursor = 0
    markdown_changed = False
    for match in _MARKDOWN_LINK.finditer(rewritten):
        if any(start < match.end() and match.start() < end for start, end in ranges):
            continue
        raw_target = match.group(2).strip()
        if raw_target.startswith(("http:", "https:", "mailto:", "#")):
            continue
        raw_path, sep, fragment = raw_target.partition("#")
        resolved = _resolve_markdown(rel, raw_path, context.pre_lookup)
        mapped = context.moved.get(resolved, "")
        if rel in context.moved and resolved:
            intended = context.moved.get(resolved, resolved)
            if _resolve_markdown(context.moved[rel], raw_path, context.post_lookup) != intended:
                mapped = intended
        if not mapped:
            continue
        new_path = mapped if raw_path.casefold().endswith(".md") else mapped[:-3]
        if new_path != raw_path:
            output.append(rewritten[cursor:match.start()])
            output.append(f"[{match.group(1)}]({new_path}{sep + fragment if sep else ''})")
            cursor = match.end()
            changed = True
            markdown_changed = True
    if markdown_changed:
        output.append(rewritten[cursor:])
        rewritten = "".join(output)
    return rewritten, changed


def _rewrite_relations(metadata: dict[str, Any], rel: str, context: _RewriteContext) -> bool:
    changed = False
    for key in RELATIONS:
        value = metadata.get(key)
        if value is None:
            continue
        values = value if isinstance(value, list) else [value]
        rewritten = []
        for item in values:
            if not isinstance(item, str):
                rewritten.append(item)
                continue
            new, hit = _mapped_value(item, rel, context)
            output_path = context.moved.get(rel, rel)
            if output_path == context.target_path and _is_target_reference(item, rel, context):
                changed = True
                continue
            if hit:
                if new not in rewritten:
                    rewritten.append(new)
                changed |= new != item
            elif new not in rewritten:
                rewritten.append(new)
        if isinstance(value, list):
            metadata[key] = rewritten
        elif rewritten:
            metadata[key] = rewritten[0]
        else:
            metadata.pop(key, None)
    return changed


def _spec_references(rel: str, page: Page, context: _RewriteContext) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    ranges = code_ranges(page.body)
    for token in iter_wikilinks(page.body):
        _, hit = _mapped_value(token.target, rel, context)
        if hit:
            found.append({"path": rel, "target": token.target})
    for match in _MARKDOWN_LINK.finditer(page.body):
        if any(start < match.end() and match.start() < end for start, end in ranges):
            continue
        raw_target = match.group(2).strip().partition("#")[0]
        if raw_target.startswith(("http:", "https:", "mailto:")):
            continue
        resolved = _resolve_markdown(rel, raw_target, context.pre_lookup)
        if resolved in context.moved:
            found.append({"path": rel, "target": unquote(raw_target)})
    for key in RELATIONS:
        value = page.metadata.get(key)
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, str) and _mapped_value(item, rel, context)[1]:
                found.append({"path": rel, "target": item})
    return found


def _rewrite_all(root: Path, batch: Batch, raw: dict[str, bytes], pages: dict[str, Page], ids: dict[str, str],
                 moved: dict[str, str], merged_ids: dict[str, str], target_path: str,
                 *, update_links: bool) -> None:
    context = _RewriteContext.create(root, pages, ids, moved, merged_ids, target_path)
    for rel, page in pages.items():
        if spec_path(rel):
            batch.unresolved_spec_references.extend(_spec_references(rel, page, context))
            continue
        if not update_links or (rel in moved and target_path in pages):
            continue
        output_path = moved.get(rel, rel)
        planned = batch.changes.get(output_path)
        base_page = parse(planned.decode()) if isinstance(planned, bytes) else page
        body, body_changed = _rewrite_body(base_page.body, rel, context)
        metadata = dict(base_page.metadata)
        meta_changed = _rewrite_relations(metadata, rel, context)
        if body_changed or meta_changed:
            metadata["updated"] = datetime.now(UTC).isoformat()
            batch.changes[output_path] = render(metadata, body)
            if output_path == rel:
                batch.read_set[rel] = digest(raw[rel])


def _expected_hash(op: dict[str, Any], data: bytes) -> None:
    if op.get("expected_hash") and digest(data) != op["expected_hash"]:
        raise EngineError("expected_hash_mismatch")


def plan_move(root: Path, op: dict[str, Any]) -> Batch:
    raw, pages, ids = _snapshot(root)
    source = _source_path(root, op, pages, ids)
    page = pages[source]
    if spec_path(source):
        raise EngineError("invalid_page_path")
    _expected_hash(op, raw[source])
    target = validate_ordinary_page_path(root, op["target_path"], pages, must_be_absent=True)
    metadata = dict(page.metadata)
    old_project = metadata.get("project", "")
    if "project" in op:
        new_project = op["project"].strip()
    else:
        source_parts, target_parts = source.split("/"), target.split("/")
        if len(target_parts) >= 4 and target_parts[1] == "projects":
            new_project = target_parts[2]
        elif (len(source_parts) >= 4 and source_parts[1] == "projects"
              and not (len(target_parts) >= 4 and target_parts[1] == "projects")
              and old_project == source_parts[2]):
            new_project = ""
        else:
            new_project = old_project
    if old_project != new_project:
        if "project" in metadata.get("locked_fields", []):
            batch_conflict = True
        else:
            batch_conflict = False
        if new_project:
            metadata["project"] = new_project
        else:
            metadata.pop("project", None)
    else:
        batch_conflict = False
    metadata["updated"] = datetime.now(UTC).isoformat()
    batch = Batch(read_set={path: digest(data) for path, data in raw.items()}, results=["committed"])
    batch.read_set[target] = None
    if batch_conflict:
        batch.conflicts.add("locked_field_violation")
    batch.changes[target] = render(metadata, page.body)
    _rewrite_all(root, batch, raw, pages, ids, {source: target}, {}, target,
                 update_links=op.get("update_links", True))
    batch.changes[source] = None
    batch.conflicts.add("lifecycle_confirmation_required")
    return batch


def _replace_facts(body: str, facts: list[tuple[str, dict[str, str]]]) -> str:
    headings = sections(body)
    parts = []
    cursor = 0
    replaced = False
    for section in headings:
        if section.level == 2 and section.title == "Facts":
            parts.append(body[cursor:section.start])
            parts.append("## Facts\n\n" + "".join(render_fact(identifier, data) for identifier, data in facts).rstrip() + "\n\n")
            cursor = section.end
            replaced = True
    parts.append(body[cursor:])
    result = "".join(parts).rstrip()
    if not replaced and facts:
        result += "\n\n## Facts\n\n" + "".join(render_fact(identifier, data) for identifier, data in facts).rstrip()
    return result + "\n"


def _merge_facts(target: Page, sources: list[Page]) -> list[tuple[str, dict[str, str]]]:
    ordered: list[tuple[str, dict[str, str], Page]] = []
    for owner in [target, *sources]:
        for fact in owner.facts:
            data = dict(fact.data)
            if owner is not target and fact.status == "active" and "project" not in data:
                old_scope = str(owner.metadata.get("project") or "")
                new_scope = str(target.metadata.get("project") or "")
                if old_scope.casefold() != new_scope.casefold():
                    data["project"] = old_scope
            ordered.append((fact.short_id, data, owner))
    kept: dict[tuple[str, str, str], tuple[str, dict[str, str]]] = {}
    result: list[tuple[str, dict[str, str]]] = []
    for identifier, data, owner in ordered:
        if data.get("status", "active") != "active":
            result.append((identifier, data))
            continue
        key = fact_key(target, data)
        if key not in kept:
            kept[key] = (identifier, data)
            result.append((identifier, data))
            continue
        kept_id, kept_data = kept[key]
        if any(data.get(field, "") != kept_data.get(field, "") for field in ("value", "evidence", "valid_until")):
            raise EngineError("fact_value_conflict")
        result.append((identifier, {**data, "status": "superseded", "superseded_by": kept_id}))
    return result


def plan_merge(root: Path, op: dict[str, Any]) -> Batch:
    if not 1 <= len(op.get("from_pages", [])) <= 10:
        raise EngineError("invalid_operation_fields")
    raw, pages, ids = _snapshot(root)
    target_path = _source_path(root, op, pages, ids)
    if spec_path(target_path):
        raise EngineError("invalid_page_path")
    _expected_hash(op, raw[target_path])
    source_paths = []
    for value in op["from_pages"]:
        path = ids.get(value) if _PAGE_ID.fullmatch(value) else Privacy.path(root, value).relative_to(root).as_posix()
        if path not in pages:
            raise EngineError("content_not_found")
        if path == target_path:
            raise EngineError("merge_self_target")
        if path in source_paths:
            raise EngineError("merge_self_target")
        if spec_path(path):
            raise EngineError("invalid_page_path")
        source_paths.append(path)
    expected = op.get("expected_source_hashes", {})
    expected_paths: dict[str, str] = {}
    for key, value in expected.items():
        path = ids.get(key) if _PAGE_ID.fullmatch(key) else Privacy.path(root, key).relative_to(root).as_posix()
        if path not in source_paths:
            raise EngineError("invalid_operation_fields")
        if path in expected_paths and expected_paths[path] != value:
            raise EngineError("invalid_operation_fields")
        expected_paths[path] = value
    for source in source_paths:
        supplied = expected_paths.get(source)
        if supplied is not None and digest(raw[source]) != supplied:
            raise EngineError("expected_hash_mismatch")
    target = pages[target_path]
    proposed = parse(op["content"])
    facts_by_id = {fact.short_id: fact for page in [target, *(pages[path] for path in source_paths)]
                   for fact in page.facts}
    for fact in proposed.facts:
        previous = facts_by_id.get(fact.short_id)
        if previous is None or previous.data != fact.data:
            raise EngineError("locked_field_violation")
    for field in SYSTEM_FIELDS:
        if field in proposed.metadata and proposed.metadata[field] != target.metadata.get(field):
            raise EngineError("locked_field_violation")
    patch = op.get("frontmatter_patch", {})
    if SYSTEM_FIELDS & patch.keys():
        raise EngineError("locked_field_violation")
    old_references = set().union(*(references(pages[path]) for path in [target_path, *source_paths]))
    if not old_references <= references(proposed):
        raise EngineError("source_removal")
    source_pages = [pages[path] for path in source_paths]
    metadata = {**target.metadata, **proposed.metadata}
    metadata.update(patch)
    for key in ("aliases", "description", "tier", "supersedes", "superseded_by", "contradicts", "extends", "related_objects"):
        if key in op:
            metadata[key] = op[key]
    metadata["updated"] = datetime.now(UTC).isoformat()
    metadata["id"] = target.page_id
    source_values = [item for page in [target, *source_pages] for item in _source_values(page)]
    for extra in (proposed.metadata.get("sources", []), patch.get("sources", [])):
        if isinstance(extra, list):
            source_values.extend(item for item in extra if isinstance(item, str))
        elif extra not in (None, ""):
            raise EngineError("invalid_sources")
    metadata["sources"] = list(dict.fromkeys(source_values))
    source_hashes: dict[str, str] = {}
    for page in [target, *source_pages]:
        hashes = page.metadata.get("source_hashes", {})
        if not isinstance(hashes, dict):
            raise EngineError("invalid_sources")
        for path, value in hashes.items():
            if path in source_hashes and source_hashes[path] != value:
                raise EngineError("expected_hash_mismatch")
            source_hashes[path] = value
    if source_hashes:
        metadata["source_hashes"] = source_hashes
    metadata["tags"] = list(dict.fromkeys(item for page in [target, *source_pages, proposed]
                                          for item in (page.metadata.get("tags", [])
                                                       if isinstance(page.metadata.get("tags", []), list) else [])
                                          if isinstance(item, str)))
    if op.get("absorb_aliases", True):
        aliases = ([item for item in metadata.get("aliases", [])
                    if isinstance(item, str) and item.strip() and len(item) <= 200]
                   if isinstance(metadata.get("aliases"), list) else [])
        for page in source_pages:
            source_aliases = page.metadata.get("aliases", [])
            aliases.append(str(page.metadata.get("title", "")))
            if isinstance(source_aliases, list):
                aliases.extend(item for item in source_aliases if isinstance(item, str)
                               and item.strip() and len(item) <= 200)
        metadata["aliases"] = list(dict.fromkeys(item for item in aliases if item.strip() and len(item) <= 200))[:50]
    merged_ids = {page_id: target.page_id for path in source_paths
                  if (page_id := pages[path].page_id) is not None and target.page_id is not None}
    rewrite_context = _RewriteContext.create(
        root, pages, ids, {path: target_path for path in source_paths}, merged_ids, target_path,
    )
    for key in RELATIONS:
        combined: list[str] = []
        for page in [target, *source_pages, proposed]:
            values = page.metadata.get(key, [])
            combined.extend(values if isinstance(values, list) else ([values] if isinstance(values, str) else []))
        for extra in (patch.get(key), op.get(key)):
            combined.extend(extra if isinstance(extra, list) else ([extra] if isinstance(extra, str) else []))
        seen_relations: set[str] = set()
        values = []
        for item in combined:
            if not isinstance(item, str) or _is_target_reference(item, target_path, rewrite_context):
                continue
            relation_key = _relation_key(item, target_path, rewrite_context)
            if relation_key not in seen_relations:
                seen_relations.add(relation_key)
                values.append(item)
        if values:
            metadata[key] = values[0] if key == "superseded_by" else values
        elif key == "superseded_by":
            metadata.pop(key, None)
        else:
            metadata[key] = []
    if any(metadata.get(field) != target.metadata.get(field)
           for field in target.metadata.get("locked_fields", [])):
        batch_locked_field_violation = True
    else:
        batch_locked_field_violation = False
    facts = _merge_facts(target, source_pages)
    body = _replace_facts(Privacy.redact_for_index(proposed.visible_body()).text, facts)
    redacted_metadata = redact_storage_value(metadata)
    if not isinstance(redacted_metadata, dict):
        raise EngineError("invalid_operation_fields")
    metadata = redacted_metadata
    merged_page = parse(render(metadata, body).decode())
    if [(fact.short_id, fact.data) for fact in merged_page.facts] != facts:
        raise EngineError("fact_value_conflict")
    archive_changes, archive_inputs = plan_archive(
        root, source_paths,
        {"merge-receipt.json": json.dumps({"target_path": target_path, "target_page_id": target.page_id,
          "merged_source_paths": source_paths, "merged_at": datetime.now(UTC).isoformat()}, ensure_ascii=False,
          sort_keys=True, separators=(",", ":")).encode()},
        "superseded",
    )
    batch = Batch(read_set={path: digest(data) for path, data in raw.items()}, results=["committed"])
    batch.changes.update({path: data for path, data in archive_changes.items() if data is not None})
    batch.read_set.update({path: digest(data) for path, data in archive_inputs.items()})
    for path, data in archive_changes.items():
        if data is not None:
            batch.read_set.setdefault(path, None)
    batch.changes[target_path] = render(merged_page.metadata, merged_page.body)
    baseline_metadata = dict(target.metadata)
    baseline_metadata["sources"] = list(dict.fromkeys(
        item for page in [target, *source_pages] for item in _source_values(page)
    ))
    if source_hashes:
        baseline_metadata["source_hashes"] = source_hashes
    else:
        baseline_metadata.pop("source_hashes", None)
    baseline = parse(render(baseline_metadata, target.body).decode())
    _validate_final(root, {target_path: baseline}, {target_path: merged_page}, batch)
    batch.changes[target_path] = render(merged_page.metadata, merged_page.body)
    if batch_locked_field_violation:
        batch.conflicts.add("locked_field_violation")
    _rewrite_all(root, batch, raw, pages, ids, {path: target_path for path in source_paths},
                 merged_ids, target_path, update_links=op.get("update_links", True))
    batch.changes.update({path: None for path in source_paths})
    batch.conflicts.add("lifecycle_confirmation_required")
    return batch
