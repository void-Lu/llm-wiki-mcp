"""Preview and commit a complete, operator-approved Raw mirror."""

from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
import base64
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Any, TYPE_CHECKING
import unicodedata
from urllib.parse import unquote
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import yaml

from app.public_contracts import PublicError, emit_diagnostic
from common.privacy import Privacy, io_path
from common.privacy_policy import normalize_vault_relative
from engine.archive import bundles
from engine.files import (
    EngineError,
    PENDING,
    STATE,
    STAGED,
    digest,
    read,
    replace,
    scan,
    stage,
    vault_lock,
)
from engine.index import documents, _raw_ignored
from engine.markdown import parse
from engine.mutations import Batch, references, source_list
from engine.crawler_manifest import inventory

if TYPE_CHECKING:
    from engine.store import Store

DIRECTORY = STATE + "/raw-sync"
SYNC_PROFILES: tuple[str, ...] = ("markdown", "manifest")
Data = dict[str, Any]


def encode(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def fingerprint(value: object) -> str:
    return sha256(encode(value)).hexdigest()


def key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _canonical_path(path: Path) -> Path:
    value = os.fspath(io_path(path).resolve())
    if os.name == "nt":
        if value.lower().startswith("\\\\?\\unc\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        value = os.path.normcase(os.path.normpath(value))
    return Path(value)


def check(value: object, code: str = "invalid_mirror") -> None:
    if value:
        return
    if code == "invalid_commit_manifest":
        raise EngineError("invalid_commit_manifest")
    if code == "managed_raw_path":
        raise EngineError("managed_raw_path")
    if code == "mirror_path_collision":
        raise EngineError("mirror_path_collision")
    if code == "incomplete_snapshot":
        raise EngineError("incomplete_snapshot")
    if code == "invalid_sources":
        raise EngineError("invalid_sources")
    if code == "adoption_required":
        raise EngineError("adoption_required")
    if code == "recovery_pending":
        raise EngineError("recovery_pending")
    if code == "plan_base_mismatch":
        raise EngineError("plan_base_mismatch")
    if code == "mirror_drift":
        raise EngineError("mirror_drift")
    if code == "staged_hash_conflict":
        raise EngineError("staged_hash_conflict")
    if code == "mirror_conflict":
        raise EngineError("mirror_conflict")
    if code == "recovery_hash_conflict":
        raise EngineError("recovery_hash_conflict")
    raise EngineError("invalid_mirror")


def validate_target(target: str) -> None:
    check(
        target.startswith("raw/sources/file/")
        and len(target.split("/")) == 4
        and normalize_vault_relative(target) == target
    )
    check(not _raw_ignored(target))
    for part in target.split("/"):
        Privacy.check_segment(part)


def state_path(root: Path, target: str) -> Path:
    validate_target(target)
    return Privacy.path(root, f"{DIRECTORY}/{fingerprint(key(target))}/current.json")


def validate_record(root: Path, record: Data) -> None:
    meta = record.get("sync")
    if (record.get("entry") != "raw_sync" or not isinstance(meta, dict)
            or set(meta) not in (
                {"files", "hash", "outside", "previous", "staged", "target"},
                {"backup", "files", "hash", "outside", "previous", "staged", "target"},
            )):
        raise EngineError("invalid_commit_manifest")
    target = meta["target"]
    current = state_path(root, target)
    staged = Privacy.path(root, meta["staged"])
    match = STAGED.fullmatch(staged.name)
    check(
        match
        and match[1] == record["operation_id"]
        and staged.parent == current.parent
        and _hash(meta["hash"])
        and _hash(meta["outside"])
        and (meta["previous"] is None or _hash(meta["previous"]))
        and isinstance(meta["files"], dict),
        "invalid_commit_manifest",
    )
    backup = meta.get("backup")
    if backup is not None:
        check(isinstance(backup, dict) and set(backup) == {"hash", "path", "staged"},
              "invalid_commit_manifest")
        backup_path = _backup_path(root, target, backup["hash"])
        backup_staged = Privacy.path(root, backup["staged"])
        backup_match = STAGED.fullmatch(backup_staged.name)
        check(
            set(backup) == {"hash", "path", "staged"}
            and backup["path"] == backup_path.relative_to(root).as_posix()
            and backup_staged.parent == backup_path.parent
            and backup_match is not None
            and backup_match[1] == record["operation_id"],
            "invalid_commit_manifest",
        )
    validate_names(set(meta["files"]))
    check(
        all(_hash(value) for value in meta["files"].values()), "invalid_commit_manifest"
    )
    for item in record["files"]:
        check(
            item["path"].startswith(target + "/")
            and item["base_hash"] == meta["files"].get(item["path"][len(target) + 1 :]),
            "invalid_commit_manifest",
        )
    check(
        record["affected_scopes"] == (["raw"] if record["files"] else []),
        "invalid_commit_manifest",
    )


def _hash(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def registry(root: Path) -> dict[str, Data]:
    result: dict[str, Data] = {}
    for path in scan(root, DIRECTORY, "current.json"):
        data = json.loads(io_path(path).read_bytes())
        value = data["state"]
        target = value["target"]
        check(
            path == state_path(root, target)
            and data["hash"] == fingerprint(value)
            and value["version"] in {1, 2}
        )
        if value["baseline"] is not None:
            result[target] = value
    # A lost registration must not silently turn into an unowned tree.
    directory = Privacy.path(root, DIRECTORY)
    if io_path(directory).exists():
        for folder in io_path(directory).iterdir():
            if io_path(folder / "registered").exists():
                check(io_path(folder / "current.json").is_file())
    return result


def guard(root: Path, paths: list[str]) -> None:
    raw = [key(p) for p in paths if p.casefold().startswith("raw/")]
    if raw:
        for target in registry(root):
            check(not any(overlap(p, key(target)) for p in raw), "managed_raw_path")


def overlap(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def tree(
    root: Path, directory: str, staged: set[str] | None = None,
    *, reject_hidden_directories: bool = False,
) -> dict[str, bytes]:
    base = root if directory == "." else Privacy.path(root, directory)
    result: dict[str, bytes] = {}
    pending = [base]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(io_path(folder)) as entries:
                children = sorted(entries, key=lambda item: item.name)
        except FileNotFoundError:
            if folder == base:
                return result
            raise
        for entry in children:
            info = entry.stat(follow_symlinks=False)
            Privacy.check_link(info)
            Privacy.check_segment(entry.name)
            path = folder / entry.name
            if stat.S_ISDIR(info.st_mode):
                check(
                    not reject_hidden_directories
                    or (not entry.name.startswith(".") and not _raw_ignored(entry.name)),
                    "incomplete_snapshot",
                )
                pending.append(path)
                continue
            name = path.relative_to(base).as_posix()
            if staged and path.relative_to(root).as_posix() in staged:
                continue
            check(not _raw_ignored(name) and normalize_vault_relative(name) == name)
            check(
                stat.S_ISREG(info.st_mode)
                and not getattr(info, "st_file_attributes", 0) & 2
            )
            result[name] = io_path(path).read_bytes()
    return result


def validate_names(names: set[str]) -> None:
    seen: dict[str, str] = {}
    files = set(map(key, names))
    for name in names:
        parts = name.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            k = key(prefix)
            check(
                seen.setdefault(k, prefix) == prefix
                and (i == len(parts) or k not in files),
                "mirror_path_collision",
            )


def snapshot(
    source: Path, root: Path, profile: str
) -> tuple[dict[str, bytes], Data, Data]:
    check(source.is_absolute() and ".." not in source.parts)
    for part in (*reversed(source.parents), source):
        if part.name:
            Privacy.check_segment(part.name)
        Privacy.check_link(io_path(part).lstat())
    source_path = _canonical_path(source)
    vault_path = _canonical_path(root)
    check(
        not source_path.is_relative_to(vault_path)
        and not vault_path.is_relative_to(source_path)
    )
    files = tree(source, ".", reject_hidden_directories=True)
    check(files, "incomplete_snapshot")
    validate_names(set(files))
    roots: Data = {}
    legacy: Data = {}
    if profile == "manifest":
        ids, roots, legacy = inventory(files, source_root_name=source.name)
    else:
        check(profile in SYNC_PROFILES and profile == "markdown")
        ids = {}
        for name, data in files.items():
            check(
                name.lower().endswith(".md") and data.decode("utf-8-sig").strip(),
                "incomplete_snapshot",
            )
            ids[name] = fingerprint(name)
    return (
        files,
        dict(
            profile=profile,
            source=fingerprint(str(source_path)),
            roots=roots,
            ids=ids,
        ),
        legacy,
    )


def references_to(root: Path, target: str, changes: Data) -> list[Data]:
    affected = {key(target + "/" + n): n for n in changes}
    conflicts = []

    def page_refs(path: str, data: bytes) -> None:
        page = parse(data.decode("utf-8-sig"))
        source_hashes = page.metadata.get("source_hashes", {})
        check(isinstance(source_hashes, dict), "invalid_sources")
        refs = {key(s.replace("\\", "/")) for s in source_list(page) | set(source_hashes)}
        text = key(unquote("\n".join(references(page))).replace("\\", "/"))
        fact_text = [
            (key(unquote("\n".join(v for v in fact.data.values() if isinstance(v, str))).replace("\\", "/")),
             fact.short_id)
            for fact in page.facts
        ]
        for full, name in affected.items():
            matching_fact = next((short_id for content, short_id in fact_text if full in content), None)
            if full in refs or full in text or matching_fact:
                expected = {key(path): value for path, value in source_hashes.items()}.get(full)
                change = changes[name]
                if (
                    change["old"] is None
                    and expected
                    and str(expected).removeprefix("sha256:") == change["new"]
                ):
                    continue
                conflict = dict(path=name, page=path, reason="referenced")
                if matching_fact:
                    conflict["short_id"] = matching_fact
                conflicts.append(conflict)

    if affected:
        for doc in documents(root, "active"):
            if doc.path.lower().endswith(".md"):
                page_refs(doc.path, doc.data)
        for manifest, bundle in bundles(root):
            if bundle.manifest.restorable:
                deps = set(bundle.manifest.dependencies) | set(bundle.members)
                for item in bundle.manifest.items:
                    deps.update(item.dependencies)
                for dep in deps:
                    if key(dep) in affected:
                        conflicts.append(
                            dict(
                                path=affected[key(dep)],
                                page=manifest,
                                reason="archive_dependency",
                            )
                        )
                for path, data in bundle.members.items():
                    if path.startswith("wiki/") and path.lower().endswith(".md"):
                        page_refs(manifest, data)
    return conflicts


def hashes(files: dict[str, bytes]) -> Data:
    return {n: digest(data) for n, data in files.items()}


def _undo_archive(files: dict[str, bytes], changes: Data) -> tuple[bytes | None, Data]:
    members = {name: digest(files[name]) if name in files else None for name in changes}
    if not any(value is not None for value in members.values()):
        return None, members
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
        for name, value in members.items():
            if value is None:
                continue
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, files[name])
    return output.getvalue(), members


def _backup_path(root: Path, target: str, archive_hash: str) -> Path:
    check(_hash(archive_hash))
    return Privacy.path(
        root,
        f"{DIRECTORY}/{fingerprint(key(target))}/backup/{archive_hash}.zip",
    )


def _read_undo(root: Path, target: str, undo: Data) -> dict[str, bytes]:
    members = undo.get("members")
    if not isinstance(members, dict):
        raise EngineError("invalid_mirror")
    check(all(
        isinstance(name, str) and (value is None or _hash(value))
        for name, value in members.items()
    ))
    names = {name for name, value in members.items() if value is not None}
    validate_names(names)
    archive_path, archive_hash = undo.get("archive"), undo.get("archive_hash")
    if not names:
        check(archive_path is None and archive_hash is None)
        return {}
    check(isinstance(archive_path, str) and archive_path == _backup_path(
        root, target, str(archive_hash)
    ).relative_to(root).as_posix())
    payload = read(_backup_path(root, target, str(archive_hash)))
    check(payload is not None and digest(payload) == archive_hash)
    with ZipFile(BytesIO(payload or b"")) as archive:
        archived_names = archive.namelist()
        check(len(archived_names) == len(set(archived_names)) and set(archived_names) == names)
        result = {name: archive.read(name) for name in archived_names}
    check(all(digest(data) == members[name] for name, data in result.items()))
    return result


def publish_backup(root: Path, record: Data) -> None:
    backup = record["sync"].get("backup")
    if backup is None:
        return
    target, operation_id = record["sync"]["target"], record["operation_id"]
    final = _backup_path(root, target, backup["hash"])
    staged = Privacy.path(root, backup["staged"])
    match = STAGED.fullmatch(staged.name)
    check(staged.parent == final.parent and match is not None and match[1] == operation_id)
    if digest(read(final)) == backup["hash"]:
        io_path(staged).unlink(missing_ok=True)
        return
    check(digest(read(staged)) == backup["hash"], "staged_hash_conflict")
    replace(staged, final)


def cleanup_backups(root: Path, target: str) -> None:
    state = registry(root).get(target)
    undo = state.get("undo") if state else None
    keep = undo.get("archive") if undo else None
    directory = state_path(root, target).parent / "backup"
    if io_path(directory).is_dir():
        for path in io_path(directory).glob("*.zip"):
            if not keep or path.name != Path(keep).name:
                io_path(path).unlink()


def outside(root: Path, target: str) -> Data:
    result = {}
    for doc in documents(root, "raw"):
        if not doc.path.startswith(target + "/"):
            check(not overlap(key(doc.path), key(target)), "mirror_path_collision")
            result[doc.path] = digest(doc.data)
    return result


def difference(old: Data, new: Data) -> Data:
    return {
        n: dict(old=old.get(n), new=new.get(n))
        for n in sorted(old.keys() | new.keys())
        if old.get(n) != new.get(n)
    }


def plan(
    root: Path,
    target: str,
    source: Path | None,
    profile: str | None,
    adopt: bool,
    restore: str | None,
) -> tuple[Data, Batch, Data]:
    validate_target(target)
    states = registry(root)
    check(
        all(t == target or not overlap(key(target), key(t)) for t in states),
        "managed_raw_path",
    )
    state = states.get(target, {})
    base = state.get("baseline")
    current = tree(root, target)
    old = hashes(current)
    if base and base["files"] != old:
        drift = difference(base["files"], old)
        drift_conflicts = [
            dict(path=name, reason="target_drift", expected=values["old"], actual=values["new"])
            for name, values in drift.items()
        ]
        return (
            dict(
                ok=False,
                status="blocked",
                code="mirror_drift",
                target=target,
                profile=base["profile"],
                roots={fingerprint(k): v for k, v in base["roots"].items()},
                groups={},
                changes=[],
                counts=dict(before=len(old), after=len(base["files"]), unchanged=0,
                            conflicts=len(drift_conflicts)),
                conflicts=drift_conflicts,
            ),
            Batch(),
            {},
        )
    legacy: Data = {}
    conflicts: list[Data] = []
    adoption_ids: Data = {}
    source_hash = None
    if restore is not None:
        check(
            source is None
            and profile is None
            and not adopt
            and base
            and restore == state["operation"]
            and state["undo"] is not None
        )
        undo = state["undo"]
        after = undo["baseline"]
        desired = current.copy()
        if "members" in undo:
            backup_files = _read_undo(root, target, undo)
            for n, value in undo["members"].items():
                if value is None:
                    del desired[n]
                else:
                    desired[n] = backup_files[n]
        else:
            check(set(undo) == {"baseline", "files", "bytes"})
            for n, value in undo["bytes"].items():
                if value is None:
                    del desired[n]
                else:
                    desired[n] = base64.b64decode(value, validate=True)
        check(hashes(desired) == undo["files"])
    else:
        if source is None:
            raise EngineError("invalid_mirror")
        files, after, legacy = snapshot(source, root, profile or "markdown")
        source_hash = fingerprint(hashes(files))
        desired = {n: files[n] for n in after["ids"]}
        after.update(
            files=hashes(desired), sizes={n: len(data) for n, data in desired.items()}
        )
        if base:
            check(
                not adopt
                and base["source"] == after["source"]
                and base["profile"] == after["profile"]
            )
            check(
                base["roots"].keys() == after["roots"].keys()
                and all(after["roots"][k] >= v for k, v in base["roots"].items()),
                "incomplete_snapshot",
            )
        else:
            check(not current or adopt, "adoption_required")
            known_legacy: Data = {}
            adopted_old = False
            if current and adopt and profile == "manifest":
                try:
                    old_ids, old_roots, known_legacy = inventory(
                        current, source_root_name=target.split("/")[-1]
                    )
                except EngineError:
                    known = set()
                else:
                    check(
                        old_roots.keys() == after["roots"].keys()
                        and all(after["roots"][k] >= v for k, v in old_roots.items()),
                        "incomplete_snapshot",
                    )
                    adoption_ids = old_ids
                    known = set(old_ids) | known_legacy.keys()
                    adopted_old = True
            else:
                known = set()
            for n, data in current.items():
                if (adopted_old and n not in known) or (not adopted_old and files.get(n) != data):
                    conflicts.append(dict(path=n, reason="unknown_owner"))
            legacy.update(known_legacy)
    validate_names(current.keys() | desired.keys())
    new = hashes(desired)
    changes = difference(old, new)
    conflicts.extend(references_to(root, target, changes))
    scope = after or base
    if scope is None:
        raise EngineError("invalid_mirror")
    moves = {
        v: n for n, v in (base or {}).get("ids", adoption_ids).items()
    }
    details = []
    groups: dict[str, Data] = {}
    for n in sorted(old.keys() | new.keys()):
        group = n.split("/")[0]
        if group in ("manifest", "_deprecated_archive") and "/" in n:
            group = n.split("/")[1]
        row = groups.setdefault(group, dict(before=0, after=0, removed=0))
        row["before"] += n in old
        row["after"] += n in new
        if n in changes:
            action = "delete" if n not in new else "add" if n not in old else "update"
            row["removed"] += action == "delete"
            previous = moves.get((after or {}).get("ids", {}).get(n))
            details.append(
                dict(
                    path=n,
                    root=group,
                    action=action,
                    reason=legacy.get(n, "restore" if restore else action),
                    **changes[n],
                    **({"moved_from": previous} if previous and previous != n else {}),
                )
            )
    for row in groups.values():
        row["removal_ratio"] = row["removed"] / max(row["before"], 1)
    report = dict(
        ok=not conflicts,
        status="blocked" if conflicts else "preview",
        target=target,
        profile=scope["profile"],
        roots={fingerprint(k): v for k, v in scope["roots"].items()},
        groups=groups,
        changes=details,
        counts=dict(
            Counter(d["action"] for d in details),
            before=len(old),
            after=len(new),
            unchanged=len(old.keys() & new.keys())
            - sum(d["action"] == "update" for d in details),
            conflicts=len(conflicts),
        ),
        conflicts=conflicts,
    )
    if conflicts:
        return dict(report, code="mirror_conflict"), Batch(), {}
    if after == base and not changes:
        return dict(report, status="noop"), Batch(), {}
    archive_data, members = (None, {}) if restore else _undo_archive(current, changes)
    archive_hash = digest(archive_data)
    archive = (
        _backup_path(root, target, archive_hash).relative_to(root).as_posix()
        if archive_hash else None
    )
    undo = None if restore else dict(
        baseline=base,
        files=old,
        members=members,
        archive=archive,
        archive_hash=archive_hash,
    )
    next_state = dict(
        version=2, target=target, baseline=after, undo=undo, input_hash=source_hash
    )
    report["plan_hash"] = fingerprint(
        [str(root), source_hash, adopt, restore, state, next_state, report]
    )
    if archive_data is not None:
        next_state["_backup_data"] = archive_data
    batch = Batch(results=["committed"])
    for n in sorted(changes, key=lambda n: n not in new):
        batch.changes[target + "/" + n] = desired.get(n)
        batch.read_set[target + "/" + n] = old.get(n)
    next_state["transition_files"] = new
    return report, batch, next_state


def _projection_state(store: Store) -> str:
    path = store.index.path("raw")
    if not io_path(path).is_file():
        return "rebuild_required"
    try:
        with store.index.snapshot("raw") as conn:
            return "fresh" if store.index.fresh("raw", conn, lambda: None) else "rebuild_required"
    except (EngineError, sqlite3.Error) as exc:
        if isinstance(exc, sqlite3.Error) or getattr(exc, "code", None) in {
            "index_missing", "index_incompatible", "index_unavailable",
        }:
            return "rebuild_required"
        raise


def sync(
    store: Store,
    *,
    target: str,
    source: Path | None = None,
    profile: str | None = None,
    adopt: bool = False,
    restore: str | None = None,
    apply: str | None = None,
) -> Data:
    root = store.root
    backup_staged: Path | None = None
    try:
        with (
            vault_lock(root, store.lock_timeout) if apply is not None else nullcontext()
        ):
            check(read(Privacy.path(root, PENDING)) is None, "recovery_pending")
            args = (root, target, source, profile, adopt, restore)
            report, batch, state = plan(*args)
            if apply is not None:
                check(report.get("plan_hash") == apply, "plan_base_mismatch")
            store._validate_projection(batch)
            if not report["ok"]:
                return {
                    **report,
                    **PublicError.from_payload(
                        report, fallback_code="invalid_mirror"
                    ).to_payload(),
                }
            if report["status"] == "noop":
                report["projection_state"] = _projection_state(store)
            if apply is None:
                return report
            backup_data = state.pop("_backup_data", None)
            op = uuid4().hex
            state["operation"] = op
            backup = None
            if backup_data is not None:
                archive_hash = str(digest(backup_data))
                archive_path = _backup_path(root, target, archive_hash)
                backup_staged = stage(archive_path, backup_data, op)
                backup = dict(
                    hash=archive_hash,
                    path=archive_path.relative_to(root).as_posix(),
                    staged=backup_staged.relative_to(root).as_posix(),
                )
            path = state_path(root, target)
            sync_data = dict(
                backup=backup,
                target=target,
                previous=digest(read(path)),
                outside=fingerprint(outside(root, target)),
                files=hashes(tree(root, target)),
            )
            record = dict(
                schema_version=1,
                entry="raw_sync",
                intent=apply,
                operation_id=op,
                request_id=None,
                plan_id=None,
                created_at=time.time(),
                results=batch.results,
                files=[],
                sync=sync_data,
                affected_scopes=["raw"] if batch.changes else [],
            )
            state["transition"] = fingerprint(
                [
                    sync_data["files"],
                    state.pop("transition_files"),
                    sync_data["outside"],
                    sync_data["previous"],
                ]
            )
            payload = encode(dict(state=state, hash=fingerprint(state)))

            def recheck() -> None:
                if source:
                    files, _, _ = snapshot(source, root, profile or "markdown")
                    check(
                        fingerprint(hashes(files)) == state["input_hash"],
                        "plan_base_mismatch",
                    )
                verify(root, record, before=True)

            result = store._publish(batch, record, payload, recheck)
            if result.get("status") == "recovery_pending":
                error = PublicError.from_payload(
                    result, fallback_code="recovery_pending"
                ).to_payload()
                return {
                    **error,
                    **{
                        name: result.get(name, fallback)
                        for name, fallback in (
                            ("operation_id", record["operation_id"]),
                            ("projection_state", "pending"),
                            ("affected_scopes", record["affected_scopes"]),
                        )
                    },
                    "status": "recovery_pending",
                    "stage": result.get("stage", "store_publish"),
                    "disk_may_be_written": True,
                }
            if not batch.changes:
                result["projection_state"] = _projection_state(store)
            return {**report, **result}
    except EngineError as exc:
        return {
            **PublicError.from_exception(exc).to_payload(),
            "status": "blocked",
        }
    except (
        ValueError,
        TypeError,
        LookupError,
        RuntimeError,
        AttributeError,
        OSError,
        sqlite3.Error,
        yaml.YAMLError,
    ) as exc:
        code = getattr(exc, "code", "invalid_mirror")
        emit_diagnostic("raw_sync.sync", code, exc, vault_root=root)
        return {
            **PublicError.from_exception(exc, fallback_code="invalid_mirror").to_payload(),
            "status": "blocked",
        }
    finally:
        if backup_staged is not None and not io_path(root / PENDING).exists():
            io_path(backup_staged).unlink(missing_ok=True)


def verify(
    root: Path, record: Data, *, before: bool = False, finished: bool = False
) -> tuple[Path, Path, Data]:
    meta = record["sync"]
    target = meta["target"]
    path = state_path(root, target)
    temp = Privacy.path(root, meta["staged"])
    match = STAGED.fullmatch(temp.name)
    check(temp.parent == path.parent and match and match[1] == record["operation_id"])
    previous = digest(read(path))
    check(
        previous == meta["previous"] or (not before and previous == meta["hash"]),
        "mirror_drift",
    )
    raw = read(path if previous == meta["hash"] else temp)
    check(raw and digest(raw) == meta["hash"], "staged_hash_conflict")
    saved = json.loads(raw or b"")
    check(
        set(saved) == {"hash", "state"}
        and saved["hash"] == fingerprint(saved["state"]),
        "invalid_commit_manifest",
    )
    state = saved["state"]
    check(state["target"] == target and state["operation"] == record["operation_id"])
    undo = state.get("undo")
    backup = meta.get("backup")
    if undo is not None:
        if "members" in undo:
            check(
                (undo.get("archive") is None and backup is None)
                or (backup is not None and undo.get("archive") == backup["path"]
                    and undo.get("archive_hash") == backup["hash"]),
                "invalid_commit_manifest",
            )
        else:
            check("backup" not in meta and set(undo) == {"baseline", "files", "bytes"},
                  "invalid_commit_manifest")
    else:
        check(backup is None, "invalid_commit_manifest")
    if backup is not None:
        staged_backup = Privacy.path(root, backup["staged"])
        final_backup = _backup_path(root, target, backup["hash"])
        check(
            digest(read(staged_backup)) == backup["hash"]
            or digest(read(final_backup)) == backup["hash"],
            "staged_hash_conflict",
        )
    expected = dict(meta["files"])
    changes = {}
    for item in record["files"]:
        check(item["path"].startswith(target + "/"))
        n = item["path"][len(target) + 1 :]
        check(expected.get(n) == item["base_hash"])
        changes[n] = dict(old=item["base_hash"], new=item["intended_hash"])
        if item["intended_hash"] is None:
            del expected[n]
        else:
            expected[n] = item["intended_hash"]
    check(
        fingerprint([meta["files"], expected, meta["outside"], meta["previous"]])
        == state["transition"]
    )
    check(not references_to(root, target, changes), "mirror_conflict")
    actual = hashes(
        tree(
            root, target, {item["staged"] for item in record["files"] if item["staged"]}
        )
    )
    if before or finished:
        check(actual == (expected if finished else meta["files"]), "mirror_drift")
    else:
        for n in expected.keys() | actual.keys() | meta["files"].keys():
            check(
                actual.get(n) in (expected.get(n), meta["files"].get(n)),
                "recovery_hash_conflict",
            )
    other = outside(root, target)
    check(fingerprint(other) == meta["outside"], "mirror_drift")
    return temp, path, {**other, **{target + "/" + n: h for n, h in expected.items()}}
