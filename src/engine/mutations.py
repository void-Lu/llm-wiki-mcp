"""Simulate ordinary writes against a batch-local Markdown view."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Callable
from stat import S_ISDIR
from typing import Any

from common.entity_layout import DEFAULT_ENTITY_CATEGORIES, is_entity_category_slug
from common.privacy import Privacy, io_path
from common.privacy_policy import redact_storage_value
from engine.files import EngineError, digest, read, scan
from engine.index import documents, is_shared_script
from engine.markdown import Fact, Page, add_fact, parse, render, render_fact, structural_text, timestamp
from retrieval.lexical_analyzer import normalize, tokens

SYSTEM_FIELDS = {"id", "source_hashes", "content_hash", "path", "lifecycle", "locked_fields"}
SHARED = ("wiki", "entities", "shared-specs")


def spec_path(path: str) -> bool:
    parts = tuple(path.casefold().split("/"))
    return parts[:3] == SHARED or (
        len(parts) >= 4 and parts[:2] == ("wiki", "projects") and parts[3] == "specs"
    )


def component(value: str) -> str:
    if not value or re.search(r"[/\\]", value):
        raise EngineError("invalid_path")
    return value


def names(page: Page, path: str) -> list[str]:
    aliases = page.metadata.get("aliases", [])
    title = page.metadata.get("title") or Path(path).stem
    entities = [fact.data["entity"] for fact in page.facts if fact.data.get("entity")]
    entity = page.metadata.get("entity")
    return [str(title), *(map(str, aliases) if isinstance(aliases, list) else []),
            *([str(entity)] if entity else []), *entities]


def source_list(page: Page) -> set[str]:
    values = page.metadata.get("sources", [])
    if not isinstance(values, list) or any(not isinstance(path, str) for path in values):
        raise EngineError("invalid_sources")
    return set(values)


def references(page: Page) -> set[str]:
    visible = structural_text(page.body)
    return {line.strip() for part in page.sections if part.level == 2 and part.title == "References"
            for line in visible[part.start:part.end].splitlines()[1:] if line.strip()}


def fact_key(page: Page, data: dict[str, str]) -> tuple[str, str, str]:
    scope = data.get("project", page.metadata.get("project", ""))
    return (
        str(scope or "").strip().casefold(),
        data["entity"].strip().casefold(), data["fact_key"].strip().casefold(),
    )


@dataclass
class Batch:
    changes: dict[str, bytes | None] = field(default_factory=dict)
    read_set: dict[str, str | None] = field(default_factory=dict)
    results: list[str] = field(default_factory=list)
    conflicts: set[str] = field(default_factory=set)
    link_suggestions: list[str] = field(default_factory=list)
    conflict_details: list[dict[str, Any]] = field(default_factory=list)
    skipped_placeholders: list[str] = field(default_factory=list)
    unresolved_spec_references: list[dict[str, str]] = field(default_factory=list)


def prepare(
    root: Path, ops: list[dict[str, Any]],
    entity_categories: tuple[str, ...] = DEFAULT_ENTITY_CATEGORIES,
) -> Batch:
    batch = Batch()
    active = {doc.path: doc.data for doc in documents(root, "active") if not is_shared_script(doc.path)}
    pages = {path: parse(data.decode()) for path, data in active.items()}
    originals = pages.copy()
    batch.read_set.update((path, digest(data)) for path, data in active.items())
    archived = list(documents(root, "archive"))
    archived_pages = [doc.page() for doc in archived if not is_shared_script(doc.path)]
    ids = [page.page_id for page in pages.values() if page.page_id is not None]
    fact_ids = [fact.short_id for page in pages.values() for fact in page.facts]
    if len(set(ids)) != len(ids) or len(set(fact_ids)) != len(fact_ids):
        raise EngineError("duplicate_id")
    maxima = {
        "P": max((int(page.page_id[2:]) for page in [*pages.values(), *archived_pages] if page.page_id), default=0),
        "M": max((int(fact.short_id[2:]) for page in [*pages.values(), *archived_pages] for fact in page.facts), default=0),
    }
    for tombstone in scan(root, "archives/purged", "*.json"):
        high_water = json.loads(io_path(tombstone).read_bytes())
        for prefix in maxima:
            maxima[prefix] = max(maxima[prefix], int(high_water[prefix]))

    def allocate(prefix: str) -> str:
        maxima[prefix] += 1
        return f"{prefix}-{maxima[prefix]:03d}"

    def put(path: str, content: bytes) -> None:
        page = parse(content.decode())
        page.metadata["updated"] = datetime.now(UTC).isoformat()
        content = render(page.metadata, page.body)
        batch.changes[path] = content
        pages[path] = parse(content.decode())

    for op in ops:
        kind = op.get("op")
        if kind == "ingest_raw":
            raw_path = Privacy.path(root, op["path"]).relative_to(root).as_posix()
            if not raw_path.startswith("raw/sources/"):
                raise EngineError("invalid_raw_path")
            current = batch.changes.get(raw_path) if raw_path in batch.changes else read(root / raw_path)
            batch.read_set.setdefault(raw_path, digest(current))
            content = op["content"].encode()
            if current is not None and current != content:
                raise EngineError("target_already_exists")
            batch.changes[raw_path] = content
            batch.results.append("noop" if current == content else "committed")
            continue
        path = _target(root, op, pages)
        old = pages.get(path)
        current = batch.changes.get(path, active.get(path))
        batch.read_set.setdefault(path, digest(current))
        if op.get("expected_absent") and current is not None:
            raise EngineError("target_already_exists")
        if "expected_hash" in op and digest(current) != op["expected_hash"]:
            raise EngineError("expected_hash_mismatch")
        if old is None:
            if kind not in {"upsert_page", "upsert_fact"}:
                raise EngineError("content_not_found")
            old = parse("")
            old.metadata.update(id=allocate("P"), title=op.get("title") or Path(path).stem,
                                type=op.get("type", "knowledge"), project=op.get("project", ""))
        if kind == "upsert_fact":
            if "aliases" in op:
                old.metadata["aliases"] = op["aliases"]
            before = batch.changes.get(path)
            status = _upsert_fact(op, path, old, pages, batch, put, allocate)
            if status != "noop_duplicate" and before == batch.changes.get(path):
                raise EngineError("invalid_fact")
            batch.results.append(status)
            continue
        if kind in {"supersede_fact", "deprecate_fact"}:
            fact = next((fact for fact in old.facts if fact.short_id == op["short_id"]), None)
            if fact is None:
                raise EngineError("fact_not_found")
            if kind == "supersede_fact":
                new_op = item_for_replacement(op, fact)
                batch.results.append(_upsert_fact(new_op, path, old, pages, batch, put, allocate))
                continue
            if fact.status == "deprecated":
                batch.results.append("noop")
                continue
            body = old.body[:fact.start] + render_fact(fact.short_id, {**fact.data, "status": "deprecated"}) + old.body[fact.end:]
            put(path, render(old.metadata, body))
            batch.results.append("committed")
            continue
        content = _page_change(op, old, batch)
        if content != current:
            put(path, content)
        batch.results.append("noop" if content == current else "committed")

    _validate_final(root, originals, pages, batch, entity_categories)
    batch.changes = {path: data for path, data in batch.changes.items() if batch.read_set[path] != digest(data)}
    changed_terms: set[str] = set()
    for path in batch.changes.keys() & pages.keys():
        changed_terms.update(tokens(" ".join(names(pages[path], path))))
    if changed_terms:
        scores = [
            (len(changed_terms.intersection(tokens(" ".join(names(page, path))))), path)
            for path, page in pages.items() if path not in batch.changes and not spec_path(path)
        ]
        batch.link_suggestions = [path for score, path in sorted(scores, key=lambda item: (-item[0], item[1]))[:5]
                                  if score]
    return batch


def item_for_replacement(op: dict[str, Any], fact: Fact) -> dict[str, Any]:
    return {**fact.data, **op, "replaces_id": fact.short_id}


def _target(root: Path, op: dict[str, Any], pages: dict[str, Page]) -> str:
    value = op.get("path")
    if value is None and op.get("page_id"):
        value = next((path for path, page in pages.items() if page.page_id == op["page_id"]), None)
        if value is None:
            raise EngineError("content_not_found")
    if value is None and op.get("short_id") and op.get("op") in {"supersede_fact", "deprecate_fact"}:
        value = next((path for path, page in pages.items()
                      if any(fact.short_id == op["short_id"] for fact in page.facts)), None)
        if value is None:
            raise EngineError("fact_not_found")
    if value is None:
        slug = op.get("slug")
        if slug is None:
            slug = re.sub(r"[\W_]+", "-", (op.get("title") or op.get("entity", "")).casefold()).strip("-")
        project = op.get("project")
        slug = component(slug)
        if project:
            value = f"wiki/projects/{component(project)}/{slug}.md"
        else:
            legacy_path = f"wiki/global/{slug}.md"
            if legacy_path in pages:
                value = legacy_path
            elif "entity_category" in op or op.get("type") == "entity":
                category = op.get("entity_category", "systems")
                if not is_entity_category_slug(category):
                    raise EngineError("invalid_path")
                value = f"wiki/entities/{component(category)}/{slug}.md"
            elif "concept_domain" in op:
                domain = op["concept_domain"]
                if not is_entity_category_slug(domain):
                    raise EngineError("invalid_path")
                value = f"wiki/concepts/{component(domain)}/{slug}.md"
            else:
                value = f"wiki/concepts/{slug}.md"
    path = Privacy.path(root, value).relative_to(root).as_posix()
    validate_ordinary_page_path(root, path, pages, must_be_absent=path not in pages)
    if path in pages and "path" not in op and "page_id" not in op and op.get("type"):
        if pages[path].metadata.get("type") not in {None, op["type"]}:
            raise EngineError("target_already_exists")
    return path


def validate_ordinary_page_path(
    root: Path, value: str, pages: dict[str, Page], *, must_be_absent: bool = False,
) -> str:
    path = Privacy.path(root, value).relative_to(root).as_posix()
    components = path.split("/")
    if (len(components) >= 4 and components[:2] == ["wiki", "entities"]
            and components[2] != "shared-specs"
            and not is_entity_category_slug(components[2])):
        raise EngineError("invalid_path")
    if not path.startswith("wiki/") or not path.endswith(".md") or spec_path(path):
        raise EngineError("invalid_page_path")
    if (path not in pages or must_be_absent) and (
        not 3 <= len(components) <= 8 or any(part.startswith(".") for part in components)
    ):
        raise EngineError("invalid_page_path")
    if any(other.casefold() == path.casefold() and other != path for other in pages):
        raise EngineError("target_already_exists")
    if must_be_absent and (path in pages or io_path(root / path).exists()):
        raise EngineError("target_already_exists")
    parent = root
    for component_name in components:
        if io_path(parent).is_dir() and any(
            sibling.name.casefold() == component_name.casefold() and sibling.name != component_name
            for sibling in io_path(parent).iterdir()
        ):
            raise EngineError("target_already_exists")
        parent /= component_name
        if parent != root / path and io_path(parent).exists() and not io_path(parent).is_dir():
            raise EngineError("target_already_exists")
    return path


def _page_change(op: dict[str, Any], page: Page, batch: Batch) -> bytes:
    kind = op.get("op")
    metadata = page.metadata.copy()
    body = page.body
    patch = op.get("frontmatter_patch") or {}
    if kind == "upsert_page":
        proposed = parse(op["content"])
        if {fact.short_id: fact.data for fact in proposed.facts} != {fact.short_id: fact.data for fact in page.facts}:
            raise EngineError("source_removal" if page.facts else "locked_field_violation")
        patch = {**proposed.metadata, **patch}
        patch.update({key: op[key] for key in ("description", "tier", "status", "superseded_by",
                                                "supersedes", "contradicts", "extends") if key in op})
        if "aliases" in op:
            patch["aliases"] = op["aliases"]
        body = proposed.body
    elif kind in {"append_bullet", "replace_section"}:
        heading = op["section"]
        matches = [s for s in page.sections if s.title == heading]
        if len(matches) != 1:
            raise EngineError("section_not_unique")
        section = matches[0]
        payload = op["content"]
        if kind == "append_bullet":
            if "\n" in payload or "\r" in payload:
                raise EngineError("invalid_bullet")
            body = body[:section.end].rstrip() + "\n- " + payload + "\n\n" + body[section.end:]
        else:
            body = body[:section.start] + f"{'#' * section.level} {heading}\n{payload.rstrip()}\n\n" + body[section.end:]
    elif kind != "frontmatter_patch":
        raise EngineError("invalid_operation")
    if any(key in SYSTEM_FIELDS and metadata.get(key) != value for key, value in patch.items()):
        raise EngineError("locked_field_violation")
    metadata.update({key: value for key, value in patch.items() if value is not None})
    for key, value in patch.items():
        if value is None:
            metadata.pop(key, None)
    changed = metadata != page.metadata or body.rstrip() != page.body.rstrip()
    if changed:
        metadata["updated"] = datetime.now(UTC).isoformat()
    locked = page.metadata.get("locked_fields", [])
    if isinstance(locked, list) and any(page.metadata.get(key) != metadata.get(key) for key in locked):
        batch.conflicts.add("locked_field_violation")
    safe_metadata = redact_storage_value(metadata)
    assert isinstance(safe_metadata, dict)
    output = render(safe_metadata, Privacy.redact_for_index(body).text)
    parsed = parse(output.decode())
    if {fact.short_id: fact.data for fact in parsed.facts} != {fact.short_id: fact.data for fact in page.facts}:
        raise EngineError("locked_field_violation")
    return output


def _upsert_fact(
    op: dict[str, Any], path: str, page: Page, pages: dict[str, Page], batch: Batch,
    put: Callable[[str, bytes], None], allocate: Callable[[str], str],
) -> str:
    data: dict[str, str] = {}
    for key in ("project", "entity", "fact_key", "value", "evidence", "valid_until"):
        if key in op and op[key] is not None:
            if not isinstance(op[key], str):
                raise EngineError("invalid_fact")
            data[key] = Privacy.redact_for_index(op[key].strip()).text
    if not all(data.get(key) for key in ("entity", "fact_key", "value")):
        raise EngineError("invalid_fact")
    if data.get("valid_until"):
        timestamp(data["valid_until"])
    normalized = fact_key(page, data)
    matches = [(other_path, other_page, fact)
               for other_path, other_page in pages.items() for fact in other_page.facts
               if fact.status == "active" and fact_key(other_page, fact.data) == normalized]
    if len(matches) > 1:
        raise EngineError("fact_value_conflict")
    if not matches and op.get("replaces_id") is not None:
        raise EngineError("invalid_replaces_id")
    if matches:
        old_path, old_page, old_fact = matches[0]
        if op.get("replaces_id") not in {None, old_fact.short_id}:
            raise EngineError("invalid_replaces_id")
        if all(data.get(key, "") == old_fact.data.get(key, "") for key in ("value", "evidence", "valid_until")):
            if "aliases" in op:
                put(old_path, render(old_page.metadata, old_page.body))
                return "committed"
            return "noop_duplicate"
        batch.conflicts.add("fact_value_conflict")
        if op.get("replaces_id") != old_fact.short_id:
            raise EngineError("fact_value_conflict")
        identifier = allocate("M")
        superseded = render_fact(old_fact.short_id, {
            **old_fact.data, "status": "superseded", "superseded_by": identifier,
        })
        body = old_page.body[:old_fact.start] + superseded + old_page.body[old_fact.end:]
        put(old_path, render(old_page.metadata, body))
        if old_path == path:
            page = pages[path]
    else:
        identifier = allocate("M")
    put(path, add_fact(page, identifier, data))
    return "committed"


def _validate_final(
    root: Path, originals: dict[str, Page], pages: dict[str, Page], batch: Batch,
    entity_categories: tuple[str, ...] = DEFAULT_ENTITY_CATEGORIES,
) -> None:
    for path in batch.changes:
        if path not in pages:
            continue
        page = pages[path]
        previous = originals.get(path)
        sources = source_list(page)
        if previous is not None:
            if not source_list(previous) <= sources or not references(previous) <= references(page):
                raise EngineError("source_removal")
            facts_by_id = {fact.short_id: fact for fact in page.facts}
            for old_fact in previous.facts:
                current = facts_by_id.get(old_fact.short_id)
                if current is None or any(
                    current.data.get(key) != value for key, value in old_fact.data.items()
                    if key not in {"status", "superseded_by"}
                ):
                    raise EngineError("source_removal")
            original_body, final_body = previous.visible_body(), page.visible_body()
            if detail := _shrink_detail(path, "body", original_body, final_body):
                batch.conflicts.add("destructive_or_duplicate")
                batch.conflict_details.append(detail)
            old_sections = _section_bodies(parse(original_body))
            new_sections = _section_bodies(parse(final_body))
            for key, text in old_sections.items():
                if detail := _shrink_detail(path, "section", text, new_sections.get(key, ""), heading=key[1]):
                    batch.conflicts.add("destructive_or_duplicate")
                    batch.conflict_details.append(detail)
        else:
            parts = path.split("/")
            if len(parts) >= 4 and parts[:2] == ["wiki", "entities"] and parts[2] != "shared-specs":
                category = parts[2]
                existing_categories = set(entity_categories)
                entities_root = Privacy.path(root, "wiki/entities")
                try:
                    entities_info = io_path(entities_root).lstat()
                except FileNotFoundError:
                    entities_info = None
                if entities_info is not None:
                    Privacy.check_link(entities_info)
                    if S_ISDIR(entities_info.st_mode):
                        for item in io_path(entities_root).iterdir():
                            item_info = io_path(item).lstat()
                            Privacy.check_link(item_info)
                            if S_ISDIR(item_info.st_mode) and is_entity_category_slug(item.name):
                                existing_categories.add(item.name)
                if category not in existing_categories:
                    batch.conflicts.add("new_entity_category_confirmation_required")
                    batch.conflict_details.append({
                        "kind": "new_entity_category", "category": category,
                        "existing_categories": sorted(existing_categories),
                    })
                for other_path, other in pages.items():
                    if other_path == path or not other_path.startswith("wiki/entities/"):
                        continue
                    other_parts = other_path.split("/")
                    if len(other_parts) < 4 or other_parts[2] in {category, "shared-specs"}:
                        continue
                    left_names = {normalize(name) for name in names(page, path)} - {""}
                    right_names = {normalize(name) for name in names(other, other_path)} - {""}
                    if match := sorted(left_names & right_names):
                        batch.conflicts.add("destructive_or_duplicate")
                        batch.conflict_details.append({
                            "kind": "cross_subdir_duplicate", "candidate_path": other_path,
                            "matched_name": match[0],
                        })
            left = set(tokens(" ".join(names(page, path))))
            scope = (page.metadata.get("project", ""), page.metadata.get("type", "knowledge"))
            for other_path, other in pages.items():
                other_scope = (other.metadata.get("project", ""), other.metadata.get("type", "knowledge"))
                if other_path == path or scope != other_scope:
                    continue
                right = set(tokens(" ".join(names(other, other_path))))
                score = len(left & right) / len(left | right) if left | right else 0
                if score >= 0.80:
                    batch.conflicts.add("destructive_or_duplicate")
                    batch.conflict_details.append({"kind": "duplicate", "candidate_path": other_path,
                                                   "jaccard": round(score, 6)})
        old_sources = source_list(previous) if previous is not None else set()
        old_hashes = previous.metadata.get("source_hashes", {}) if previous is not None else {}
        if not isinstance(old_hashes, dict):
            raise EngineError("invalid_sources")
        hashes = dict(old_hashes)
        for source in sources:
            normalized = Privacy.path(root, source).relative_to(root).as_posix()
            if normalized != source or not source.startswith("raw/"):
                raise EngineError("invalid_sources")
            disk = read(root / source)
            batch.read_set[source] = digest(disk)
            data = batch.changes.get(source, disk)
            if data is None:
                if source not in old_sources:
                    raise EngineError("source_not_found")
                page.metadata["review_required"] = True
            elif source not in old_sources:
                hashes[source] = digest(data)
            elif source not in hashes:
                page.metadata.update(provenance_unverified=True, review_required=True)
            elif str(hashes[source]).removeprefix("sha256:") != digest(data):
                page.metadata["review_required"] = True
        if hashes:
            page.metadata["source_hashes"] = hashes
        if sources:
            batch.changes[path] = render(page.metadata, page.body)
    all_ids = [page.page_id for page in pages.values() if page.page_id is not None]
    fact_ids = [fact.short_id for page in pages.values() for fact in page.facts]
    if len(all_ids) != len(set(all_ids)) or len(fact_ids) != len(set(fact_ids)):
        raise EngineError("duplicate_id")


def _section_bodies(page: Page) -> dict[tuple[int, str, int], str]:
    counts: dict[tuple[int, str], int] = {}
    bodies = {}
    for section in page.sections:
        key = (section.level, section.title)
        counts[key] = counts.get(key, 0) + 1
        content = page.body[section.start:section.end].partition("\n")[2]
        bodies[(*key, counts[key])] = content
    return bodies


def _shrink_detail(
    path: str, scope: str, original: str, final: str, *, heading: str | None = None,
) -> dict[str, Any] | None:
    before = len(" ".join(structural_text(original).split()))
    after = len(" ".join(structural_text(final).split()))
    if before > 0 and 10 * after < 7 * before:
        detail: dict[str, Any] = {"kind": "shrink", "path": path, "scope": scope,
                                  "old_length": before, "new_length": after}
        if heading is not None:
            safe_heading = Privacy.redact_for_index(heading).text
            if safe_heading.strip():
                detail["heading"] = safe_heading
        return detail
    return None

