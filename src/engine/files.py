"""Vault-relative file primitives and the shared cross-process writer lock."""
from __future__ import annotations

import errno
import logging
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from fnmatch import fnmatchcase
from hashlib import sha256
from pathlib import Path
from stat import S_ISDIR
from tempfile import NamedTemporaryFile
from time import monotonic, sleep

from common.privacy import Privacy, io_path

STATE = ".llm-wiki"
PENDING = f"{STATE}/pending-commit.json"
STAGED = re.compile(r"\.llm-wiki-([0-9a-f]{32})-[\w-]+\.tmp")


class EngineError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def digest(data: bytes | None) -> str | None:
    return sha256(data).hexdigest() if data is not None else None


def read(path: Path) -> bytes | None:
    try:
        return io_path(path).read_bytes()
    except FileNotFoundError:
        return None


def check_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(io_path(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def stage(target: Path, data: bytes, operation_id: str) -> Path:
    io_path(target.parent).mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=io_path(target.parent), prefix=f".llm-wiki-{operation_id}-", suffix=".tmp", delete=False,
        ) as handle:
            temporary = target.parent / Path(handle.name).name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        check_directory(target.parent)
        return temporary
    except BaseException:
        if temporary is not None:
            try:
                io_path(temporary).unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).warning("staging_cleanup_failed")
        raise


def replace(source: Path, target: Path) -> None:
    os.replace(io_path(source), io_path(target))
    check_directory(target.parent)


def scan(root: Path, directory: str, pattern: str = "*.md") -> Iterator[Path]:
    base = root if directory == "." else Privacy.path(root, directory)
    pending = [base]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(io_path(folder)) as entries:
                children = sorted(entries, key=lambda item: item.name)
        except FileNotFoundError:
            if folder == base:
                return
            raise
        subdirs = []
        files = []
        for entry in children:
            info = entry.stat(follow_symlinks=False)
            Privacy.check_link(info)
            if S_ISDIR(info.st_mode):
                Privacy.check_segment(entry.name)
                subdirs.append(folder / entry.name)
            elif fnmatchcase(entry.name, pattern):
                Privacy.check_segment(entry.name)
                files.append(folder / entry.name)
        pending.extend(reversed(subdirs))
        yield from files


@contextmanager
def vault_lock(root: Path, timeout: float) -> Iterator[None]:
    lock = Privacy.path(root, f"{STATE}/engine.lock")
    io_path(lock.parent).mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + timeout
    with io_path(lock).open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt
        else:
            import fcntl
        while True:
            try:
                handle.seek(0)
                if sys.platform == "win32":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise EngineError("vault_busy") from exc
                sleep(min(0.025, remaining))
        yield

