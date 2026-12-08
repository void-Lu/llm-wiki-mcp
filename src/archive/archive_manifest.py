"""Stable archive manifests and path/hash validation."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import yaml

from archive.archive_models import ArchiveAttachment, ArchiveError, ArchiveItem, ArchiveManifest, is_archive_reason
from common.privacy import io_path


def content_hash(path: Path) -> str:
    return "sha256:" + sha256(io_path(path).read_bytes()).hexdigest()


def vault_relative(root: Path, path: Path) -> str:
    """Return a resolved path relative to ``root``.

    This helper intentionally performs true path trimming after resolution;
    unlike ``normalize_vault_relative``, it is not a locator-validation policy
    and must retain archive manifest semantics.
    """

    resolved_root = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise ArchiveError("path_escape", "archive path must remain inside the vault")
    return resolved.relative_to(resolved_root).as_posix()


def stable_manifest_yaml(manifest: ArchiveManifest) -> str:
    # safe_dump preserves insertion order; ArchiveManifest.to_dict owns that order.
    return yaml.safe_dump(manifest.to_dict(), allow_unicode=True, sort_keys=False, default_flow_style=False)


def write_manifest(bundle: Path, manifest: ArchiveManifest) -> Path:
    io_path(bundle).mkdir(parents=True, exist_ok=True)
    target = bundle / "manifest.yaml"
    if io_path(target).exists():
        raise ArchiveError("immutable_bundle", "a committed archive manifest cannot be modified")
    io_path(target).write_text(stable_manifest_yaml(manifest), encoding="utf-8", newline="\n")
    return target


def load_manifest(bundle: Path) -> ArchiveManifest:
    path = bundle / "manifest.yaml"
    try:
        payload = yaml.safe_load(io_path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ArchiveError("archive_manifest_invalid", "archive manifest cannot be read") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ArchiveError("archive_manifest_invalid", "archive manifest schema is invalid")
    try:
        items = tuple(
            ArchiveItem(
                original_path=str(item["original_path"]), archive_path=str(item["archive_path"]),
                content_hash=str(item["content_hash"]), kind=item["kind"],
                dependencies=tuple(map(str, item.get("dependencies", []))), passage_ids=tuple(map(str, item.get("passage_ids", []))),
            )
            for item in payload["items"]
        )
        raw_reason = payload["reason"]
        if not isinstance(raw_reason, str) or not raw_reason:
            raise ArchiveError("archive_manifest_invalid", "archive manifest has an invalid reason")
        # Older MCP versions accepted arbitrary reasons. Treat those committed
        # manifests as the manual lifecycle class without rewriting the bundle.
        reason = raw_reason if is_archive_reason(raw_reason) else "manual"
        manifest = ArchiveManifest(
            archive_id=str(payload["archive_id"]), operation_id=str(payload["operation_id"]),
            reason=reason, archived_at=str(payload["archived_at"]), items=items,
            actor=str(payload.get("actor", "unknown")), replaced_by=payload.get("replaced_by"),
            restorable=bool(payload.get("restorable", True)), schema_version=int(payload["schema_version"]),
            dependencies=tuple(map(str, payload.get("dependencies", []))), passage_ids=tuple(map(str, payload.get("passage_ids", []))),
            attachments=tuple(
                ArchiveAttachment(
                    archive_path=str(item["archive_path"]),
                    content_hash=str(item["content_hash"]),
                )
                for item in payload.get("attachments", [])
            ),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ArchiveError("archive_manifest_invalid", "archive manifest has invalid fields") from exc
    if any(
        not _safe_relative(item.original_path)
        or item.original_path != item.archive_path
        or not item.original_path.startswith(("wiki/", "raw/"))
        for item in manifest.items
    ):
        raise ArchiveError("archive_manifest_invalid", "archive manifest contains an unsafe path")
    item_paths = {item.archive_path for item in manifest.items}
    attachment_paths = [attachment.archive_path for attachment in manifest.attachments]
    if (
        len(attachment_paths) != len(set(attachment_paths))
        or any(
            not _safe_relative(path)
            or path == "manifest.yaml"
            or path in item_paths
            for path in attachment_paths
        )
    ):
        raise ArchiveError("archive_manifest_invalid", "archive manifest contains an unsafe attachment path")
    return manifest


def verify_bundle(root: Path, bundle: Path) -> ArchiveManifest:
    manifest = load_manifest(bundle)
    if bundle.name != manifest.archive_id:
        raise ArchiveError("archive_manifest_invalid", "bundle name does not match archive id")
    for item in manifest.items:
        payload = bundle / item.archive_path
        if not payload.is_file() or not payload.resolve().is_relative_to(bundle.resolve()):
            raise ArchiveError("archive_payload_missing", f"missing archive payload: {item.original_path}")
        if content_hash(payload) != item.content_hash:
            raise ArchiveError("archive_hash_mismatch", f"archive payload hash differs: {item.original_path}")
    for attachment in manifest.attachments:
        payload = bundle / attachment.archive_path
        if not payload.is_file() or not payload.resolve().is_relative_to(bundle.resolve()):
            raise ArchiveError("archive_payload_missing", f"missing archive attachment: {attachment.archive_path}")
        if content_hash(payload) != attachment.content_hash:
            raise ArchiveError("archive_hash_mismatch", f"archive attachment hash differs: {attachment.archive_path}")
    return manifest


def _safe_relative(value: str) -> bool:
    path = Path(value)
    return bool(value) and not path.is_absolute() and "\\" not in value and all(part not in {"", ".", ".."} for part in path.parts)
