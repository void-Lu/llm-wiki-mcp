"""Bulk raw indexing and resumable, offline distillation jobs."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from common.privacy import Privacy, io_path
from common.privacy_policy import normalize_vault_relative
from engine.files import EngineError, PENDING, STATE, digest, read, replace, stage, vault_lock
from engine.index import IndexStore, documents
from engine.store import Store
from retrieval.lexical_analyzer import cjk_tokens, code_tokens, tokens

_NOISE = {".git", ".obsidian", "node_modules", "__pycache__", ".venv"}
_JOB = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def simhash64(text: str) -> int:
    vector = [0] * 64
    values = code_tokens(text) + cjk_tokens(text)
    if not values:
        if not text:
            return 0
        value = int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "big")
        return value - (1 << 64) if value >= (1 << 63) else value
    for token in values:
        value = int.from_bytes(hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "big")
        for bit in range(64):
            vector[bit] += 1 if value & (1 << bit) else -1
    value = sum(1 << bit for bit, weight in enumerate(vector) if weight >= 0)
    return value - (1 << 64) if value >= (1 << 63) else value


def hamming_distance64(left: int, right: int) -> int:
    return ((left ^ right) & 0xFFFFFFFFFFFFFFFF).bit_count()


class _Bands:
    def __init__(self) -> None:
        self.buckets: list[dict[int, list[int]]] = [defaultdict(list) for _ in range(4)]
        self.values: list[int] = []
        self.seen: list[int] = []
        self.generation = 0

    def add(self, value: int) -> bool:
        unsigned = value & 0xFFFFFFFFFFFFFFFF
        self.generation += 1
        generation = self.generation
        for band, bucket in enumerate(self.buckets):
            for index in bucket.get((unsigned >> (band * 16)) & 0xFFFF, ()):
                if self.seen[index] == generation:
                    continue
                self.seen[index] = generation
                if hamming_distance64(value, self.values[index]) <= 3:
                    return False
        index = len(self.values)
        self.values.append(value)
        self.seen.append(0)
        for band, bucket in enumerate(self.buckets):
            bucket[(unsigned >> (band * 16)) & 0xFFFF].append(index)
        return True


def _read_markdown(source: Path) -> list[tuple[str, bytes, int]]:
    found: list[tuple[str, bytes, int]] = []
    pending = [source]
    while pending:
        folder = pending.pop()
        with os.scandir(io_path(folder)) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        dirs: list[Path] = []
        for entry in children:
            if entry.name.startswith(".") or entry.name.casefold() in _NOISE:
                continue
            info = entry.stat(follow_symlinks=False)
            Privacy.check_link(info)
            Privacy.check_segment(entry.name)
            path = folder / entry.name
            if stat.S_ISDIR(info.st_mode):
                dirs.append(path)
            elif entry.name.lower().endswith(".md"):
                relative = path.relative_to(source).as_posix()
                try:
                    data = io_path(path).read_bytes().removeprefix(b"\xef\xbb\xbf")
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if data.strip():
                    found.append((relative, data, info.st_mtime_ns))
        pending.extend(reversed(dirs))
    return found


def bulk_import_index_first(
    src_dir: str | Path, vault: str | Path, project: str | None = None, copy_files: bool = True,
) -> dict[str, Any]:
    source = Path(src_dir).expanduser().resolve()
    root = Path(vault).expanduser().resolve()
    if not io_path(source).is_dir() or not io_path(root).is_dir():
        raise EngineError("missing_vault_root")
    if not copy_files:
        try:
            source.relative_to((root / "raw").resolve())
        except ValueError as exc:
            raise EngineError("invalid_raw_path") from exc
    if project:
        normalize_vault_relative(project)
        if "/" in project:
            raise EngineError("invalid_raw_path")

    index = IndexStore(root)
    raw_documents = list(documents(root, "raw")) if not copy_files else None
    source_prefix = source.relative_to(root).as_posix() if not copy_files else ""
    if raw_documents is None:
        incoming = _read_markdown(source)
    else:
        source_subtree = source_prefix.rstrip("/") + "/"
        incoming = [
            (doc.path.removeprefix(source_subtree), doc.data.removeprefix(b"\xef\xbb\xbf"), doc.mtime_ns)
            for doc in raw_documents
            if doc.path.startswith(source_subtree) and doc.path.casefold().endswith(".md")
            and doc.data.removeprefix(b"\xef\xbb\xbf").strip()
        ]
    exact: set[str] = set()
    bands = _Bands()
    accepted: list[tuple[str, bytes, int, int]] = []
    raw_simhashes: dict[str, int] = {}
    exact_hashes: dict[str, int] = {}
    exact_count = near_count = 0
    for relative, data, mtime in incoming:
        checksum = str(digest(data))
        if checksum in exact:
            exact_count += 1
            if not copy_files:
                raw_simhashes[f"{source_prefix}/{relative}"] = exact_hashes[checksum]
            continue
        exact.add(checksum)
        text = Privacy.redact_for_index(data.decode("utf-8-sig")).text
        fingerprint_value = simhash64(text)
        exact_hashes[checksum] = fingerprint_value
        if not copy_files:
            raw_simhashes[f"{source_prefix}/{relative}"] = fingerprint_value
        if not bands.add(fingerprint_value):
            near_count += 1
            continue
        accepted.append((relative, data, mtime, fingerprint_value))

    copy_seconds = 0.0
    operation_id = uuid4().hex
    with vault_lock(root, 10):
        if read(Privacy.path(root, PENDING)) is not None:
            raise EngineError("recovery_pending")
        if copy_files:
            started = time.perf_counter()
            dest_prefix = f"raw/sources/projects/{project}" if project else "raw/sources/references"
            for relative, data, _, fingerprint_value in accepted:
                target = normalize_vault_relative(f"{dest_prefix}/{relative}")
                path = Privacy.path(root, target)
                content = data.removeprefix(b"\xef\xbb\xbf")
                if io_path(path).is_file() and read(path) != content:
                    target = normalize_vault_relative(
                        f"{dest_prefix}/{str(digest(relative.encode()))[:12]}-{Path(relative).name}"
                    )
                    path = Privacy.path(root, target)
                    if io_path(path).is_file() and read(path) != content:
                        raise EngineError("target_already_exists")
                if not io_path(path).is_file() or read(path) != content:
                    io_path(path.parent).mkdir(parents=True, exist_ok=True)
                    replace(stage(path, content, operation_id), path)
                raw_simhashes[target] = fingerprint_value
            copy_seconds = time.perf_counter() - started
        index.publish(("raw",), operation_id=f"bulk-{operation_id}", raw_simhashes=raw_simhashes,
                      raw_documents=raw_documents)

    return {"ok": True, "mode": "index-first", "imported": len(accepted), "indexed": len(incoming),
            "exact_duplicates": exact_count, "simhash_duplicates": near_count, "copy_seconds": copy_seconds}

def _job_dir(root: Path, job_id: str) -> Path:
    if not _JOB.fullmatch(job_id):
        raise EngineError("invalid_import_job")
    return Privacy.path(root, f"{STATE}/import-jobs/{job_id}")


def _atomic_write(path: Path, content: bytes) -> None:
    replace(stage(path, content, uuid4().hex), path)


def bulk_import_distill_prepare(src_dir: str | Path, vault: str | Path, *, job_id: str) -> dict[str, Any]:
    root = Path(vault).expanduser().resolve()
    source = Path(src_dir).expanduser().resolve()
    try:
        source.relative_to((root / "raw").resolve())
    except ValueError as exc:
        raise EngineError("invalid_raw_path") from exc
    documents = []
    seen: set[str] = set()
    bands = _Bands()
    for relative, data, _ in _read_markdown(source):
        text = Privacy.redact_for_index(data.decode("utf-8-sig")).text
        signature = str(digest(data))
        value = simhash64(text)
        if signature in seen or not bands.add(value):
            continue
        seen.add(signature)
        documents.append({"path": (source / relative).relative_to(root).as_posix(),
                          "title": next((line.lstrip("# ").strip() for line in text.splitlines() if line.startswith("#")), Path(relative).stem),
                          "text": text[:12000], "simhash64": value})
    job = _job_dir(root, job_id)
    batches = [documents[i:i + 8] for i in range(0, len(documents), 8)]
    batch_path = job / "batches.jsonl"
    with vault_lock(root, 10):
        if read(Privacy.path(root, PENDING)) is not None:
            raise EngineError("recovery_pending")
        io_path(job).mkdir(parents=True, exist_ok=True)
        if read(batch_path) is None:
            data = "".join(json.dumps({"batch": i, "documents": batch}, ensure_ascii=False) + "\n"
                           for i, batch in enumerate(batches)).encode("utf-8")
            _atomic_write(batch_path, data)
    return {"ok": True, "mode": "distill-prepare", "job_id": job_id,
            "documents": len(documents), "batches": len(batches)}


def bulk_import_distill_commit(vault: str | Path, *, job_id: str) -> dict[str, Any]:
    root = Path(vault).expanduser().resolve()
    job = _job_dir(root, job_id)
    progress = job / "committed.jsonl"
    with vault_lock(root, 10):
        if read(Privacy.path(root, PENDING)) is not None:
            raise EngineError("recovery_pending")
        staging_data = read(job / "staging.jsonl")
        completed = set((read(progress) or b"").decode("utf-8").splitlines())
    if staging_data is None:
        raise EngineError("import_staging_not_found")

    parsed: list[Any] = []
    for line in staging_data.decode("utf-8-sig").splitlines():
        if line.strip():
            value = json.loads(line)
            parsed.extend(value if isinstance(value, list) else [value])
    groups: dict[tuple[str, str, str], list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for position, op in enumerate(parsed):
        if (isinstance(op, dict) and op.get("op") == "upsert_fact"
                and all(isinstance(op.get(field), str) and op[field] for field in ("entity", "fact_key", "value"))):
            groups[(str(op.get("project", "")).casefold(), op["entity"].casefold(), op["fact_key"].casefold())].append((position, op))

    conflicts: list[str] = []
    excluded: set[int] = set()
    conflicts.extend(f"Staging item {position} is not a PatchOp object"
                     for position, op in enumerate(parsed) if not isinstance(op, dict))
    for key, values in groups.items():
        conflicting: list[tuple[int, dict[str, Any], int, dict[str, Any]]] = []
        token_sets = [(position, op, set(tokens(op["value"]))) for position, op in values]
        for left in range(len(token_sets)):
            for right in range(left + 1, len(token_sets)):
                _, first, first_tokens = token_sets[left]
                _, second, second_tokens = token_sets[right]
                overlap = len(first_tokens & second_tokens) / max(1, len(first_tokens | second_tokens))
                if overlap <= 0.92:
                    conflicting.append((token_sets[left][0], first, token_sets[right][0], second))
        if conflicting:
            excluded.update(position for position, _ in values)
            for _, first, _, second in conflicting:
                left_value = Privacy.redact_for_index(first["value"]).text
                right_value = Privacy.redact_for_index(second["value"]).text
                conflicts.append(f"Conflicting values for {key[1]}/{key[2]}: {left_value} | {right_value}")
        else:
            excluded.update(position for position, _ in values[1:])

    accepted = [op for position, op in enumerate(parsed) if position not in excluded and isinstance(op, dict)]
    store = Store(root)
    for offset in range(0, len(accepted), 20):
        batch_number = str(offset // 20)
        if batch_number in completed:
            continue
        result = store.execute(accepted[offset:offset + 20], request_id=f"bulk-distill-{job_id}-{batch_number}")
        if result.get("ok") and result.get("status") in {"committed", "noop"}:
            with vault_lock(root, 10):
                progress_now = set((read(progress) or b"").decode("utf-8").splitlines())
                progress_now.add(batch_number)
                _atomic_write(progress, ("".join(f"{item}\n" for item in sorted(progress_now, key=int))).encode("utf-8"))
                completed = progress_now
        elif result.get("status") == "confirmation_required":
            conflicts.append(f"Batch {batch_number} requires confirmation: {result.get('plan_id', '')}")
        else:
            conflicts.append(f"Batch {batch_number} failed: {result.get('code', 'write_failed')}")

    report = job / "conflicts_report.md"
    report_content = "# Import conflicts\n\n" + ("\n".join(f"- {line}" for line in conflicts) or "No conflicts.\n")
    with vault_lock(root, 10):
        if read(Privacy.path(root, PENDING)) is not None:
            raise EngineError("recovery_pending")
        _atomic_write(report, report_content.encode("utf-8"))
    return {"ok": not conflicts, "mode": "distill-commit", "job_id": job_id,
            "committed": len(completed), "conflicts": len(conflicts), "conflicts_report": report.name}
