"""Plan immutable v1 archive bundles and validate all members before projection."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Mapping
from uuid import uuid4

import yaml

from archive.archive_manifest import load_manifest, stable_manifest_yaml
from archive.archive_models import (
    ArchiveAttachment,
    ArchiveItem,
    ArchiveManifest,
    is_archive_reason,
)
from common.privacy import Privacy, io_path
from engine.files import EngineError, digest, read, scan
from engine.markdown import parse, render

BUNDLES = "archives/bundles"
_BUNDLE = re.compile(r"archives/bundles/[0-9]{4}/(?:0[1-9]|1[0-2])/[^/]+/manifest\.yaml")


@dataclass(frozen=True)
class Bundle:
    manifest: ArchiveManifest
    reason: str
    members: dict[str, bytes]
    read_set: dict[str, bytes]


def read_bundle(root: Path, manifest_path: str) -> Bundle:
    if not _BUNDLE.fullmatch(manifest_path):
        raise EngineError("archive_manifest_invalid")
    manifest_file = Privacy.path(root, manifest_path)
    original = io_path(manifest_file).read_bytes()
    manifest = load_manifest(io_path(manifest_file).parent)
    raw = yaml.safe_load(original)
    if (manifest.archive_id != manifest_file.parent.name or not manifest.items
            or io_path(manifest_file).read_bytes() != original
            or type(raw.get("restorable", True)) is not bool):
        raise EngineError("archive_manifest_invalid")
    members: dict[str, bytes] = {}
    read_set = {manifest_path: original}
    seen = {manifest_path.casefold()}
    members_and_attachments: tuple[ArchiveItem | ArchiveAttachment, ...] = (*manifest.items, *manifest.attachments)
    for item in members_and_attachments:
        member = manifest_file.parent / item.archive_path
        relative = member.relative_to(root).as_posix()
        if relative.casefold() in seen:
            raise EngineError("archive_manifest_invalid")
        seen.add(relative.casefold())
        data = io_path(Privacy.path(root, relative)).read_bytes()
        if "sha256:" + str(digest(data)) != item.content_hash:
            raise EngineError("archive_hash_mismatch")
        read_set[relative] = data
        if isinstance(item, ArchiveItem):
            Privacy.path(root, item.original_path)
            if item.kind != ("knowledge" if item.original_path.startswith("wiki/") else "raw"):
                raise EngineError("archive_manifest_invalid")
            for dependency in item.dependencies:
                Privacy.path(root, dependency)
            members[item.original_path] = data
    for dependency in manifest.dependencies:
        Privacy.path(root, dependency)
    return Bundle(manifest, raw["reason"], members, read_set)


def bundles(root: Path) -> Iterator[tuple[str, Bundle]]:
    for path in scan(root, BUNDLES, "manifest.yaml"):
        relative = path.relative_to(root).as_posix()
        if _BUNDLE.fullmatch(relative):
            yield relative, read_bundle(root, relative)


def plan_archive(
    root: Path,
    paths: list[str],
    attachments: Mapping[str, bytes],
    reason: str,
) -> tuple[dict[str, bytes | None], dict[str, bytes]]:
    mapped = {"retired": "deprecated", "duplicate": "superseded"}.get(reason, reason)
    if not paths or not is_archive_reason(mapped):
        raise EngineError("invalid_archive_request")
    now = datetime.now(UTC)
    identifier = uuid4().hex
    base = f"{BUNDLES}/{now:%Y/%m}/{identifier}"
    changes: dict[str, bytes | None] = {}
    inputs: dict[str, bytes] = {}
    items = []
    for value in paths:
        target = Privacy.path(root, value).relative_to(root).as_posix()
        if not target.startswith(("wiki/", "raw/")) or target in inputs:
            raise EngineError("invalid_archive_target")
        data = read(root / target)
        if data is None:
            raise EngineError("content_not_found")
        kind: Literal["knowledge", "raw"] = "knowledge" if target.startswith("wiki/") else "raw"
        dependencies = []
        if kind == "knowledge" and target.endswith(".md"):
            sources = parse(data.decode()).metadata.get("sources", [])
            if not isinstance(sources, list):
                raise EngineError("invalid_sources")
            for source in sources:
                if not isinstance(source, str) or not source.startswith("raw/"):
                    raise EngineError("invalid_sources")
                dependency = Privacy.path(root, source).relative_to(root).as_posix()
                dependencies.append(dependency)
        items.append(ArchiveItem(target, target, "sha256:" + str(digest(data)), kind, tuple(sorted(set(dependencies)))))
        inputs[target] = data
        changes[f"{base}/{target}"] = data
    attachment_rows = []
    for name, data in attachments.items():
        path = Privacy.path(root, f"{base}/{name}").relative_to(root).as_posix()
        if path.casefold() in {p.casefold() for p in changes} or path.casefold() == f"{base}/manifest.yaml".casefold():
            raise EngineError("invalid_archive_attachment")
        changes[path] = data
        attachment_rows.append(ArchiveAttachment(path.removeprefix(base + "/"), "sha256:" + str(digest(data))))
    payload_paths = sorted(path.casefold() for path in changes)
    payload_set = set(payload_paths)
    if any(parent.as_posix() in payload_set for path in payload_paths for parent in Path(path).parents):
        raise EngineError("invalid_archive_attachment")
    dependencies_union = tuple(sorted({path for item in items for path in item.dependencies}))
    manifest = ArchiveManifest(identifier, identifier, mapped, now.isoformat(), tuple(items), dependencies=dependencies_union,
                               attachments=tuple(attachment_rows))
    changes[f"{base}/manifest.yaml"] = stable_manifest_yaml(manifest).encode()
    changes.update(dict.fromkeys(inputs))
    return changes, inputs


def plan_restore(
    root: Path, archive_id: str,
) -> tuple[dict[str, bytes | None], dict[str, bytes], list[str], list[str]]:
    matches = [bundle for _, bundle in bundles(root) if bundle.manifest.archive_id == archive_id]
    if len(matches) != 1 or not matches[0].manifest.restorable:
        raise EngineError("archive_not_restorable")
    bundle = matches[0]
    dependencies = set(bundle.manifest.dependencies) | {
        dependency for item in bundle.manifest.items for dependency in item.dependencies
    }
    bundled_raw = {path for path in bundle.members if path.startswith("raw/")}
    missing = sorted({dependency for dependency in dependencies
                      if dependency.startswith("raw/")
                      and dependency not in bundled_raw
                      and not io_path(Privacy.path(root, dependency)).is_file()})
    changes: dict[str, bytes | None] = {}
    flagged: list[str] = []
    for path, data in bundle.members.items():
        current = read(Privacy.path(root, path))
        if current is not None and current != data:
            raise EngineError("restore_target_conflict")
        changes[path] = data
    for item in bundle.manifest.items:
        if (item.kind != "knowledge" or not item.original_path.startswith("wiki/")
                or not item.original_path.lower().endswith(".md")
                or not set(item.dependencies).intersection(missing)):
            continue
        archived_page = changes.get(item.original_path)
        if archived_page is None:
            raise EngineError("archive_manifest_invalid")
        page = parse(archived_page.decode("utf-8"))
        changes[item.original_path] = render({**page.metadata, "review_required": True}, page.body)
        flagged.append(item.original_path)
    return changes, bundle.read_set, missing, sorted(flagged)


def plan_purge(root: Path, archive_id: str) -> tuple[dict[str, bytes | None], dict[str, bytes | None]]:
    matches = [bundle for _, bundle in bundles(root) if bundle.manifest.archive_id == archive_id]
    if len(matches) != 1:
        raise EngineError("archive_not_found" if not matches else "archive_ambiguous")
    bundle = matches[0]
    if any(io_path(Privacy.path(root, path)).exists() for path in bundle.members):
        raise EngineError("purge_active_reference")
    raw = {path for path in bundle.members if path.startswith("raw/")}
    if raw:
        for file in scan(root, "wiki"):
            sources = parse(file.read_text(encoding="utf-8")).metadata.get("sources", [])
            if isinstance(sources, list) and raw.intersection(item for item in sources if isinstance(item, str)):
                raise EngineError("purge_active_reference")
    high_water = {"P": 0, "M": 0}
    for path, data in bundle.members.items():
        if not path.startswith("wiki/") or not path.endswith(".md"):
            continue
        page = parse(data.decode("utf-8"))
        if page.page_id:
            high_water["P"] = max(high_water["P"], int(page.page_id[2:]))
        for fact in page.facts:
            high_water["M"] = max(high_water["M"], int(fact.short_id[2:]))
    tombstone = f"archives/purged/{archive_id}.json"
    inputs: dict[str, bytes | None] = dict(bundle.read_set)
    inputs[tombstone] = read(Privacy.path(root, tombstone))
    if inputs[tombstone] is not None:
        raise EngineError("archive_already_purged")
    changes: dict[str, bytes | None] = dict.fromkeys(bundle.read_set)
    changes[tombstone] = json.dumps(high_water).encode()
    return changes, inputs

