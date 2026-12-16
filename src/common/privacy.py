"""Privacy boundary shared by engine reads and writes."""
from pathlib import Path
from functools import lru_cache
import os
from os import stat_result
import re
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISLNK

from common.content_redaction import redact_for_index
from common.privacy_policy import LocatorError, normalize_vault_relative, project_public_value

_RESERVED_WINDOWS_SEGMENT = re.compile(r"^(?:con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])(?:\..*)?$", re.IGNORECASE)


def io_path(path: Path) -> Path:
    """Return a Windows extended-length path for filesystem calls."""
    if os.name != "nt":
        return path
    value = os.fspath(path)
    # Keep room for the staged filename when callers pass a directory path.
    if value.startswith("\\\\?\\"):
        return path
    length = len(value) if value.isascii() else len(value.encode("utf-16-le", "surrogatepass")) // 2
    if path.is_absolute() and length + 64 < 260:
        return path
    value = str(path.absolute())
    if value.startswith("\\\\?\\"):
        return Path(value)
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def canonical_path(path: Path) -> Path:
    value = os.fspath(io_path(path.expanduser()).resolve())
    if os.name == "nt":
        if value.lower().startswith("\\\\?\\unc\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        value = os.path.normcase(os.path.normpath(value))
    return Path(value)


class Privacy:
    redact_for_index = staticmethod(redact_for_index)
    project_public_result = staticmethod(project_public_value)

    @staticmethod
    @lru_cache(maxsize=2048)
    def check_segment(part: str) -> None:
        if (_RESERVED_WINDOWS_SEGMENT.fullmatch(part) or part.endswith((".", " "))
                or any(char in ':<>"/\\|?*' or ord(char) < 32 for char in part)):
            raise LocatorError("invalid_path")

    @staticmethod
    def check_link(info: stat_result) -> None:
        if S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
            raise LocatorError("path_escape")

    @staticmethod
    def path(root: Path, value: str, *, check_sensitive: bool = True) -> Path:
        relative = normalize_vault_relative(value, check_sensitive=check_sensitive)
        current = root
        for part in relative.split("/"):
            Privacy.check_segment(part)
            current /= part
            try:
                info = io_path(current).lstat()
            except FileNotFoundError:
                continue
            Privacy.check_link(info)
        return current


def external_output_path(path: Path, roots: tuple[Path, ...], *, require_absolute: bool = False) -> Path:
    output = path.expanduser()
    if require_absolute and not output.is_absolute():
        raise LocatorError("path_escape")
    if not output.is_absolute():
        output = Path.cwd() / output
    canonical_output = canonical_path(output)
    if any(
        canonical_output == canonical_root or canonical_output.is_relative_to(canonical_root)
        for canonical_root in map(canonical_path, roots)
    ):
        raise LocatorError("path_escape")
    for parent in (output, *output.parents):
        try:
            Privacy.check_link(io_path(parent).lstat())
        except FileNotFoundError:
            continue
    return output

